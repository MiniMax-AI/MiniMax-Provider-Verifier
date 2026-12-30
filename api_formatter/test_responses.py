"""MiniMax-M4 Responses: https://platform.minimax.io/docs/api-reference/responses-create"""
import json

import pytest

from native_parity import install
from native_cases import MODES, PROMPT, NativeCases, count, string


@pytest.mark.responses
class TestResponses(NativeCases):
    path = '/v1/responses'
    auto = 'auto'
    path_var = 'M4_RESPONSES_PATH'
    input_key = 'input'
    limit = 'max_output_tokens'

    @staticmethod
    def build(prompt=PROMPT, parts=False, history=(), media=(), schema=None, system=None, effort=None):
        blocks = [{'type': 'input_' + kind, kind + '_url': {'url': url, **opts} if opts else url}
                  for kind, url, opts in media]
        content = [*blocks, dict(type='input_text', text=prompt)] if parts or media else prompt
        payload = dict(input=[*history, dict(role='user', content=content)], max_output_tokens=4096)
        if system:
            payload['instructions'] = system
        if schema is not None:
            payload['tools'] = [dict(type='function', name='echo', description='Echo the input.', parameters=schema)]
        if effort:
            payload['reasoning'] = dict(effort=effort)
        return payload

    @staticmethod
    def assemble(events):
        assert events and events[0]['type'] == 'response.created'
        last = events[-1]
        assert last['type'] in ('response.completed', 'response.incomplete'), last['type']
        response = last['response']
        assert last['type'] == 'response.' + response['status']
        items, closed, fragments, done = {}, {}, {}, {}
        previous = -1
        for event in events:
            kind = event['type']
            seq = count(event['sequence_number'])
            assert seq > previous, (previous, seq)
            previous = seq
            if kind in ('response.created', 'response.in_progress', 'response.completed', 'response.incomplete'):
                assert event['response']['id'] == response['id']
                if kind == 'response.created':
                    assert event is events[0]
                if kind in ('response.completed', 'response.incomplete'):
                    assert event is last
                continue
            idx = count(event['output_index'])
            if kind == 'response.output_item.added':
                assert idx not in items
                items[idx] = event['item']
                continue
            assert idx in items and idx not in closed, (kind, idx)
            item = items[idx]
            if kind == 'response.output_item.done':
                final = event['item']
                assert final['id'] == item['id'] and final['type'] == item['type']
                if item['type'] == 'function_call':
                    for field in ('name', 'call_id'):
                        if item.get(field):
                            assert final[field] == item[field], (idx, field)
                assert final == response['output'][idx], idx
                closed[idx] = final
                continue
            assert kind.startswith('response.') and event['item_id'] == item['id']
            if kind.startswith(('response.output_text.', 'response.function_call_arguments.', 'response.reasoning_text.')):
                _, field, phase = kind.split('.')
                args = field == 'function_call_arguments'
                expected_type = {'output_text': 'message', 'reasoning_text': 'reasoning',
                                 'function_call_arguments': 'function_call'}[field]
                assert item['type'] == expected_type, (idx, field)
                if args and event.get('name') and item.get('name'):
                    assert event['name'] == item['name']
                part = None if args else count(event['content_index'])
                key = idx, part, field
                assert key not in done, key
                if phase == 'delta':
                    assert isinstance(event['delta'], str)
                    fragments.setdefault(key, []).append(event['delta'])
                else:
                    assert phase == 'done'
                    done[key] = event['arguments' if args else 'text']
                    assert ''.join(fragments.get(key, [])) == done[key], key
        assert set(closed) == set(items) == set(range(len(response['output'])))
        if response['status'] == 'completed':
            assert fragments.keys() <= done.keys()
            for idx, item in closed.items():
                if item['type'] == 'function_call':
                    assert done[idx, None, 'function_call_arguments'] == item['arguments']
                for i, part in enumerate(item.get('content') or []):
                    if part['type'] in ('output_text', 'reasoning_text'):
                        assert done[idx, i, part['type']] == part['text']
        return response

    @staticmethod
    def text(body):
        return ''.join(p['text'] for item in body['output'] if item['type'] == 'message'
                       for p in item['content'] if p['type'] == 'output_text')

    @staticmethod
    def calls(body):
        return [(item['call_id'], item['name'], json.loads(item['arguments']))
                for item in body['output'] if item['type'] == 'function_call']

    @staticmethod
    def truncated(body):
        return body['status'] == 'incomplete'

    def validate(self, body, payload):
        assert body['object'] == 'response' and body['status'] in ('completed', 'incomplete')
        assert not body.get('error') and isinstance(body['output'], list)
        string(body['id'])
        string(body['model'])
        if self.truncated(body):
            assert body['incomplete_details']['reason'] == 'max_output_tokens'
        usage = body['usage']
        tokens = self.output_tokens(usage, payload)
        assert count(usage['input_tokens']) + tokens == count(usage['total_tokens'])
        assert count((usage.get('output_tokens_details') or {}).get('reasoning_tokens', 0)) <= tokens
        assert count((usage.get('input_tokens_details') or {}).get('cached_tokens', 0)) <= usage['input_tokens']
        ids = set()
        for item in body['output']:
            assert string(item['id']) not in ids
            ids.add(item['id'])
            if item['type'] == 'message':
                assert item['role'] == 'assistant' and isinstance(item['content'], list)
                for part in item['content']:
                    assert part['type'] == 'output_text' and isinstance(part['text'], str)
            elif item['type'] == 'function_call':
                assert isinstance(item['arguments'], str)
            else:
                assert item['type'] == 'reasoning'
        calls = self.calls(body)
        assert len({cid for cid, _, _ in calls}) == len(calls)
        for cid, name, args in calls:
            string(cid)
            assert name in {t['name'] for t in payload.get('tools', [])} and isinstance(args, dict)

    @staticmethod
    def followup(payload, first, prompt):
        payload['input'].extend(first['output'])
        payload['input'].append(dict(role='user', content=prompt))

    @staticmethod
    def replay(payload, first, calls):
        payload['input'].extend(first['output'])
        payload['input'].extend(dict(type='function_call_output', call_id=cid, output='hello')
                                for cid, _, _ in calls)

    @pytest.mark.text
    @MODES
    def test_string_input(self, stream):
        payload = dict(self.build(), input=PROMPT, stream=stream)
        assert string(self.text(self.send(payload)))

    @pytest.mark.text
    @MODES
    def test_metadata(self, stream):
        metadata = {'case': 'm4', 'language': '中文'}
        body = self.send(dict(self.build(), stream=stream, metadata=metadata))
        assert body['metadata'] == metadata and string(self.text(body))

    @pytest.mark.text
    @MODES
    def test_reasoning_none_rejected(self, stream):
        self.send(dict(self.build(effort='none'), stream=stream), negative=True)


install(globals(), TestResponses, 'responses')
