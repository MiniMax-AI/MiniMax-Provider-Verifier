"""MiniMax-M4 Anthropic Messages: https://platform.minimax.io/docs/api-reference/text-anthropic-api"""
import json

import pytest

from native_parity import install
from native_cases import MODES, PROMPT, NativeCases, count, string


@pytest.mark.anthropic
class TestAnthropic(NativeCases):
    path = '/anthropic/v1/messages'
    auto = {'type': 'auto'}
    path_var = 'M4_ANTHROPIC_PATH'
    headers = {'anthropic-version': '2023-06-01'}
    input_key = 'messages'
    limit = 'max_tokens'

    @staticmethod
    def build(prompt=PROMPT, parts=False, history=(), media=(), schema=None, system=None, effort=None):
        blocks = []
        for kind, url, opts in media:
            if url.startswith('data:'):
                mime, data = url[5:].split(';base64,', 1)
                source = dict(type='base64', media_type=mime, data=data)
            else:
                source = dict(type='url', url=url)
            blocks.append(dict(type=kind, source={**source, **opts}))
        content = [*blocks, dict(type='text', text=prompt)] if media or parts else prompt
        payload = dict(messages=[*history, dict(role='user', content=content)], max_tokens=4096)
        if system:
            payload['system'] = system
        if schema is not None:
            payload['tools'] = [dict(name='echo', description='Echo the input.', input_schema=schema)]
        if effort:
            payload.update(thinking={'type': 'adaptive'}, output_config={'effort': effort})
        return payload

    @staticmethod
    def assemble(events):
        assert events and events[0]['type'] == 'message_start' and events[-1]['type'] == 'message_stop'
        message = dict(events[0]['message'])
        assert message['content'] == [] and message.get('stop_reason') is None
        message['usage'] = dict(message['usage'])
        blocks, active, finished = [], None, False
        for event in events[1:-1]:
            kind = event['type']
            if kind == 'ping':
                continue
            assert not finished, kind
            if kind == 'message_delta':
                assert active is None and string(event['delta']['stop_reason'])
                message.update(event['delta'])
                count(event['usage']['output_tokens'])
                message['usage'].update(event['usage'])
                finished = True
                continue
            assert count(event['index']) == len(blocks), event
            if kind == 'content_block_start':
                assert active is None
                active = dict(event['content_block'])
                fragments = []
            elif kind == 'content_block_delta':
                assert active is not None
                delta = event['delta']
                block, field = {'text_delta': ('text', 'text'), 'thinking_delta': ('thinking', 'thinking'),
                                'signature_delta': ('thinking', 'signature'),
                                'input_json_delta': ('tool_use', 'partial_json')}[delta['type']]
                assert active['type'] == block and isinstance(delta[field], str)
                assert not any(delta.get(other) for other in ('text', 'thinking', 'partial_json') if other != field)
                if field == 'partial_json':
                    fragments.append(delta[field])
                else:
                    active[field] = active.get(field, '') + delta[field]
            else:
                assert kind == 'content_block_stop' and active is not None, kind
                if fragments and ''.join(fragments):
                    active['input'] = json.loads(''.join(fragments))
                blocks.append(active)
                active = None
        assert finished and active is None
        message['content'] = blocks
        return message

    @staticmethod
    def text(body):
        return ''.join(b['text'] for b in body['content'] if b['type'] == 'text')

    @staticmethod
    def calls(body):
        return [(b['id'], b['name'], b['input']) for b in body['content'] if b['type'] == 'tool_use']

    @staticmethod
    def truncated(body):
        return body['stop_reason'] == 'max_tokens'

    def validate(self, body, payload):
        assert body['type'] == 'message' and body['role'] == 'assistant'
        string(body['id'])
        string(body['model'])
        assert body['stop_reason'] in ('end_turn', 'stop_sequence', 'tool_use', 'max_tokens')
        usage = body['usage']
        count(usage['input_tokens'])
        self.output_tokens(usage, payload)
        for key in ('cache_creation_input_tokens', 'cache_read_input_tokens'):
            if key in usage:
                count(usage[key])
        generation = usage.get('output_tokens_details') or {}
        if 'thinking_tokens' in generation:
            assert count(generation['thinking_tokens']) <= usage['output_tokens']
        assert isinstance(body['content'], list)
        for block in body['content']:
            kind = block['type']
            if kind == 'tool_use':
                string(block['id'])
                assert string(block['name']) in {t['name'] for t in payload.get('tools', [])}
                assert isinstance(block['input'], dict)
            elif kind == 'redacted_thinking':
                string(block['data'])
            else:
                assert kind in ('thinking', 'text') and isinstance(block[kind], str)
        ids = [cid for cid, _, _ in self.calls(body)]
        assert len(set(ids)) == len(ids)
        assert bool(ids) == (body['stop_reason'] == 'tool_use')

    @staticmethod
    def followup(payload, first, prompt):
        payload['messages'].extend([dict(role='assistant', content=first['content']),
                                    dict(role='user', content=prompt)])

    @staticmethod
    def replay(payload, first, calls):
        payload['messages'].extend([
            dict(role='assistant', content=first['content']),
            dict(role='user', content=[dict(type='tool_result', tool_use_id=cid, content='hello')
                                       for cid, _, _ in calls]),
        ])

    @pytest.mark.text
    @MODES
    def test_system_blocks(self, stream):
        self.answer(stream, system=[dict(type='text', text='Answer briefly.')])

    @pytest.mark.text
    @MODES
    def test_disabled_thinking_rejected(self, stream):
        self.send(dict(self.build(), thinking={'type': 'disabled'}, stream=stream), negative=True)


install(globals(), TestAnthropic, 'anthropic')
