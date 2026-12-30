"""Run shared scenario assertions only AFTER validating the native wire response.

The Chat module owns fixtures, prompts, thresholds and parameter grids. Its wire
contract tests are not portable: see coverage() for their native counterparts.
"""
import json

import pytest

import helpers
import test_chat_completions as chat


def part(client, block):
    kind = block['type']
    if kind == 'text':
        return {'type': 'text' if client.input_key == 'messages' else 'input_text', 'text': block['text']}
    assert kind in ('image_url', 'video_url'), kind
    value = block[kind]
    opts = dict(value) if isinstance(value, dict) else {'url': value}
    url = opts.pop('url')
    built = client.build(media=[(kind[:-4], url, opts)])
    return built[client.input_key][0]['content'][0]


def turn(client, msg):
    anth = client.input_key == 'messages'
    role, content = msg['role'], msg.get('content')
    if isinstance(content, list):
        content = [part(client, b) for b in content]
    if role == 'tool':
        if anth:
            result = dict(type='tool_result', tool_use_id=msg['tool_call_id'])
            if 'content' in msg:
                result['content'] = content
            return [dict(role='user', content=[result])]
        item = dict(type='function_call_output', call_id=msg['tool_call_id'])
        if 'content' in msg:
            item['output'] = content
        return [item]
    calls = msg.get('tool_calls') or []
    if not calls:
        return [dict(role=role, content=content)]
    items = []
    if content:
        items.extend([dict(type='text', text=content)] if anth else [dict(role=role, content=content)])
    for call in calls:
        fn = call['function']
        if anth:
            items.append(dict(type='tool_use', id=call['id'], name=fn['name'], input=json.loads(fn['arguments'])))
        else:
            items.append(dict(type='function_call', call_id=call['id'], name=fn['name'], arguments=fn['arguments']))
    return [dict(role='assistant', content=items)] if anth else items


def native_request(client, payload, stream):
    """Translate scenario inputs; never forward the Chat envelope or its stream options."""
    anth = client.input_key == 'messages'
    out = {client.input_key: [], client.limit: payload.get('max_tokens', helpers.DEFAULT_MAX_TOKENS or 4096)}
    unknown = set(payload) - {'messages','model','stream','stream_options','tools','tool_choice','max_tokens',
                              'reasoning_effort','thinking','top_p','temperature','parallel_tool_calls',
                              'reasoning_split','prompt_cache_key'}
    assert not unknown, f'unmapped Chat fields: {unknown}'
    if stream is not None:
        out['stream'] = stream
    system = []
    history = out[client.input_key]
    last_tool = False
    for msg in payload['messages']:
        if msg['role'] == 'system':
            assert isinstance(msg['content'], str), 'multimodal system is not a native instruction'
            system.append(msg['content'])
            continue
        turns = turn(client, msg)
        tool = msg['role'] == 'tool'
        if anth and tool and last_tool:
            history[-1]['content'].extend(turns[0]['content'])
        else:
            history.extend(turns)
        last_tool = tool
    if system:
        if anth:
            out['system'] = [dict(type='text', text=s) for s in system] if len(system) > 1 else system[0]
        else:
            out['instructions'] = '\n'.join(system)
    for key in ('model', 'temperature', 'top_p'):
        if key in payload:
            out[key] = payload[key]
    if 'tools' in payload:
        out['tools'] = []
        for tool in payload['tools']:
            fn = dict(tool['function'])
            if anth:
                if 'parameters' in fn:
                    fn['input_schema'] = fn.pop('parameters')
            else:
                fn['type'] = 'function'
            out['tools'].append(fn)
    choice = payload.get('tool_choice')
    if choice == 'auto':
        out['tool_choice'] = client.auto
    elif choice is not None:
        out['tool_choice'] = dict(type='tool' if anth else 'function', name=choice['function']['name'])
    if 'parallel_tool_calls' in payload:
        if anth:
            out['tool_choice'] = dict(out.get('tool_choice', client.auto), disable_parallel_tool_use=not payload['parallel_tool_calls'])
        else:
            out['parallel_tool_calls'] = payload['parallel_tool_calls']
    mode = payload.get('thinking', {}).get('type')
    effort = payload.get('reasoning_effort')
    if anth:
        if mode or effort:
            out['thinking'] = dict(type=mode or 'adaptive')
        if effort:
            out['output_config'] = dict(effort=effort)
    elif effort or mode:
        out['reasoning'] = dict(effort=effort or ('high' if mode == 'adaptive' else mode))
    return out


def semantic_result(client, response, trace_id, streamed):
    """A completed-message view for business assertions, NOT a simulated SSE stream."""
    usage = response['usage']
    inputs, outputs = usage['input_tokens'], usage['output_tokens']
    details = dict(usage.get('input_tokens_details') or {})
    generation = dict(usage.get('output_tokens_details') or {})
    if client.input_key == 'messages':
        inputs += usage.get('cache_creation_input_tokens', 0) + usage.get('cache_read_input_tokens', 0)
        if 'cache_read_input_tokens' in usage:
            details['cached_tokens'] = usage['cache_read_input_tokens']
        if 'thinking_tokens' in generation:
            generation['reasoning_tokens'] = generation['thinking_tokens']
        thinking = ''.join(b['thinking'] for b in response['content'] if b['type'] == 'thinking')
        args = [json.dumps(b['input'], ensure_ascii=False) for b in response['content'] if b['type'] == 'tool_use']
    else:
        thinking = ''.join(p['text'] for b in response['output'] if b['type'] == 'reasoning'
                           for p in b.get('content') or [] if p['type'] == 'reasoning_text')
        args = [b['arguments'] for b in response['output'] if b['type'] == 'function_call']
    totals = dict(prompt_tokens=inputs, completion_tokens=outputs, total_tokens=usage.get('total_tokens', inputs + outputs),
                  prompt_tokens_details=details, completion_tokens_details=generation)
    msg = dict(role='assistant', content=client.text(response), reasoning_content=thinking)
    calls = client.calls(response)
    if calls:
        msg['tool_calls'] = [dict(type='function', id=cid, function=dict(name=name, arguments=arguments))
                             for (cid, name, _), arguments in zip(calls, args, strict=True)]
    finish = 'length' if client.truncated(response) else 'tool_calls' if calls else 'stop'
    body = dict(id=response['id'], model=response['model'], usage=totals,
                choices=[dict(message=msg, finish_reason=finish)])
    return dict(status=200, body=body, trace_id=trace_id, native_stream=streamed, stream=False)


def check_success(result, msg='', finish=None, **kwargs):
    helpers.assert_oai_success(result)
    if finish:
        assert chat._finish(result) == finish, msg


def check_stream(result, msg=''):
    check_success(result, msg)
    assert result['native_stream'], msg


class Scenario:
    @pytest.fixture(autouse=True)
    def route_scenario(self, monkeypatch):
        client = self.protocol()

        def send(payload, stream=False, timeout=helpers.TIMEOUT):
            request = native_request(client, payload, stream)
            try:
                body, trace = client.send(request, scenario=True, timeout=timeout)
            except ScenarioRejection as exc:
                return exc.result
            if payload.get('reasoning_split'):
                assert '<think>' not in client.text(body).lower()
            return semantic_result(client, body, trace, stream)

        def accepted(payload, msg='', timeout=300):
            result = send(payload, None, timeout)
            check_success(result, msg)
            return result

        # pytest rolls back these bindings after each item. No mutation of helpers,
        # request logging or native validators; xdist workers are separate processes.
        monkeypatch.setattr(chat, 'oai_chat', send)
        monkeypatch.setattr(chat, 'assert_request_accepted', accepted)
        monkeypatch.setattr(chat, 'assert_oai_stream_success', check_stream)
        monkeypatch.setattr(chat, 'assert_chat_completion_strict', check_success)
        monkeypatch.setattr(chat, '_assert_contract', check_success)


class ScenarioRejection(Exception):
    def __init__(self, status, body, trace):
        self.result = dict(status=status, body=body, trace_id=trace, stream=False)
        super().__init__(status, trace)


# Native assertions for purposes that cannot be checked on an aggregated Chat view.
BOTH = pytest.mark.parametrize('stream', [False, True], ids=['json', 'sse'])


class NativeChecks:
    @pytest.mark.text
    def test_native_assistant_parts(self):
        block = 'text' if self.input_key == 'messages' else 'output_text'
        history = [dict(role='user', content='Hello'),
                   dict(role='assistant', content=[dict(type=block, text='Hello.')])]
        self.answer(False, history=history, prompt='Continue with a greeting.')

    @pytest.mark.parametrize('payload,expected', [
        pytest.param(p, finish, id=name, marks=pytest.mark.image if name == 'image_input' else pytest.mark.text)
        for name, p, finish in chat.SSE_CONTRACT_SCENARIOS
    ])
    def test_native_sse_contract(self, payload, expected):
        body = self.send(native_request(self, payload, True))
        assert self.truncated(body) == (expected == 'length')
        assert bool(self.calls(body)) == (expected == 'tool_calls')
        if expected == 'stop':
            assert self.text(body).strip() and '<think>' not in self.text(body).lower()
        if payload.get('reasoning_effort'):
            assert semantic_result(self, body, body['id'], True)['body']['choices'][0]['message']['reasoning_content'].strip()

    @pytest.mark.text
    @pytest.mark.probabilistic
    def test_native_parallel_identity(self):
        prompt = 'In parallel call echo_a with text apple and echo_b with text pear. Make both calls now.'
        tools = [helpers.tool_fn('echo_' + suffix, parameters=chat.ECHO_TOOL_OAI['function']['parameters'],
                                 description='Echo text') for suffix in ('a', 'b')]
        q = dict(messages=helpers.oai_simple_messages(prompt), tools=tools, tool_choice='auto', parallel_tool_calls=True)
        b = self.send(native_request(self, q, True))
        calls = self.calls(b)
        assert len(calls) == 2 and len({cid for cid, _, _ in calls}) == 2
        assert {name: a['text'] for _, name, a in calls} == {'echo_a': 'apple', 'echo_b': 'pear'}

    @pytest.mark.text
    @pytest.mark.parametrize('limit', [1, 20])
    @BOTH
    def test_native_metered_truncation(self, stream, limit):
        p = self.build(prompt='Write a detailed 2000 word essay on the history of tea.')
        p.update(stream=stream, **{self.limit: limit})
        b = self.send(p)
        assert self.truncated(b) and b['usage']['output_tokens'] == limit
        assert semantic_result(self, b, b['id'], stream)['body']['usage']['prompt_tokens'] > 0

    @pytest.mark.text
    def test_native_stream_metering(self):
        counts = []
        for stream in (False, True):
            body = self.answer(stream)
            usage = semantic_result(self, body, body['id'], stream)['body']['usage']
            counts.append(usage['prompt_tokens'])
        assert counts[0] == counts[1] > 0

    @pytest.mark.text
    def test_native_utf8_stream(self):
        for _ in range(20):
            b = self.answer(True, prompt='请用一行输出 50 个不同的彩色 emoji，编号 1 到 50，如 😁😂🤣😊🙃。')
            assert '\ufffd' not in self.text(b)

    @pytest.mark.text
    @pytest.mark.parametrize('auto', [True, False])
    def test_native_stream_call(self, auto):
        q = dict(messages=helpers.oai_simple_messages('Use get_weather to look up Beijing.'),
                 tools=[chat.WEATHER_TOOL_OAI])
        if auto:
            q['tool_choice'] = 'auto'
        b, trace = self.send(native_request(self, q, True), scenario=True)
        assert trace and not self.truncated(b)
        calls = self.calls(b)
        assert calls and all(n == 'get_weather' and 'beijing' in a['location'].lower() for _, n, a in calls)

    @pytest.mark.text
    @pytest.mark.slow
    @BOTH
    @pytest.mark.parametrize('tokens', [512000, 524288])
    def test_native_large_prompt(self, stream, tokens):
        p = self.build(system=' test' * tokens, prompt='Reply with the single word OK.')
        p.update(stream=stream, **{self.limit: 16})
        b = self.send(p, timeout=600)
        used = semantic_result(self, b, b['id'], stream)['body']['usage']['prompt_tokens']
        assert tokens <= used <= 1_000_000 - 16

    @pytest.mark.text
    @pytest.mark.slow
    @BOTH
    @pytest.mark.parametrize('size', ['below_512k', 'full', '1m'])
    def test_native_novel(self, stream, size):
        name = 'xiyouji_1m_long_context.txt' if size == '1m' else 'xiyouji_long_context.txt'
        text = (chat.FIXTURES_DIR / name).read_text(encoding='utf-8')
        if size == 'below_512k':
            assert len(text) >= 624000
            text = text[:624000]
        p = self.build(system=text, prompt='以上是《西游记》的部分原文。请问这部小说的主角叫什么名字？只回答名字。')
        p.update(stream=stream, **{self.limit: 4096 if size == 'full' else 512})
        try:
            b, _ = self.send(p, scenario=True, timeout=600)
        except ScenarioRejection as exc:
            assert size != 'below_512k' and exc.result['status'] in (400, 413, 422), exc.result
            return
        assert any(name in self.text(b) for name in ('悟空', '唐僧', '三藏', '玄奘', 'Wukong', 'Tripitaka', 'Tang Sanzang'))

    @pytest.mark.text
    @pytest.mark.parametrize('effort', ['low', 'max'])
    @BOTH
    def test_native_reasoning_stream_accounting(self, stream, effort):
        b = self.answer(stream, prompt='Explain why 23 times 47 is not 1080.', effort=effort)
        u = b['usage']
        key = 'thinking_tokens' if self.input_key == 'messages' else 'reasoning_tokens'
        assert 0 < u['output_tokens_details'][key] <= u['output_tokens']
        assert '<think>' not in self.text(b).lower()


# Routes are explicit so a new Chat-only wire assertion cannot silently become a
# shared scenario. Class entries cover a whole group; function entries override it.
ROUTES = {
    'TestSSEStream': 'test_01_text_envelope / assemble',
    'TestStreamProtocol': 'test_native_sse_contract / assemble / validate',
    'test_02_09_tool_call_index_unique_in_chunk': 'test_native_parallel_identity / assemble',
    'test_02_10_tool_call_identity_stable': 'test_native_parallel_identity / assemble',
    'test_02_14_stream_omitted_returns_json': 'test_01_text_envelope[omitted]',
    'test_02_07_content_and_reasoning_content_not_coexist_in_chunk': 'test_native_sse_contract[reasoning] / assemble',
    'TestVideoStreamUsage': 'test_16_video / assemble',
    'TestImageSystemMultimodal': 'N/A: system/instructions 不是原生多模态输入，不能改作 user 图片冒充',
    'TestPassthroughParams': 'N/A: Chat user 标识与原生 metadata 不等价',
    'test_01_01_text_non_stream': 'test_01_text_envelope',
    'test_02_07_stream_no_utf8_replacement_char_in_emoji': 'test_native_utf8_stream',
    'test_02_20_stream_reasoning_tokens_within_completion': 'test_native_reasoning_stream_accounting',
    'test_02_11_image_stream_usage_only_in_last_chunk': 'test_12_image_formats / assemble',
    'test_03_04_history_message_forms': '部分: test_native_assistant_parts / test_03_history；name/refusal 不是两个协议共有的历史字段',
    'test_06_09_max_tokens_at_256k': 'test_06_max_budget',
    'test_06_11_max_completion_tokens_at_256k': 'test_06_max_budget',
    'test_07_03_assistant_no_content_field_with_tool_calls': 'test_07_02_assistant_null_content_with_tool_calls（原生仅工具块）',
    'test_10_01_response_field_completeness': 'test_01_text_envelope / validate',
    'test_10_02_usage_token_math': 'validate / test_native_stream_metering',
    'test_10_03_usage_field_types': 'validate',
    'test_10_07_stream_prompt_tokens_aggregated': 'test_native_stream_metering',
    'test_10_09_usage_present_when_max_tokens_1_non_stream': 'test_native_metered_truncation',
    'test_10_10_usage_present_when_max_tokens_1_stream': 'test_native_metered_truncation',
    'test_10_11_stream_truncated_usage_within_budget': 'test_native_metered_truncation',
    'test_13_02_tool_call_stream': 'test_native_stream_call',
    'test_13_09_tool_stream_auto': 'test_native_stream_call',
    'test_17_03_long_input_512k': 'test_native_large_prompt',
    'test_17_04_real_text_512k_xiyouji': 'test_native_novel',
    'test_17_05_xiyouji_below_524288_tokens': 'test_native_novel',
    'test_17_06_real_text_1m_xiyouji': 'test_native_novel',
    'test_29_01_prompt_cache_key': 'N/A: Chat 缓存键；命中行为另由 test_10_04_cached_tokens_presence 检查',
    'test_01_01_valid_effort_accepted': 'test_04_reasoning',
}


def coverage(cls, method, anth):
    if not anth:
        if method in ('test_01_02_thinking_enabled_forced', 'test_01_10_effort_with_thinking_enabled'):
            return '部分: test_native_reasoning_stream_accounting；无独立 enabled 开关'
        if method in ('test_01_06_effort_with_thinking_disabled', 'test_01_03_none_rejected_or_thinking_off'):
            return 'test_reasoning_none_rejected'
        if method == 'test_04_03_thinking_invalid_value':
            return 'test_01_04_out_of_enum_ignored'
    return ROUTES.get(method, ROUTES.get(cls))


def install(namespace, protocol, marker):
    """Keep pytest parameter ids, modalities, timeouts and fixture skips from the source."""
    for name, cls in vars(chat).items():
        if not name.startswith('Test') or not isinstance(cls, type):
            continue
        exclude = {m: None for m in vars(cls) if m.startswith('test_') and coverage(name, m, marker == 'anthropic')}
        if not any(m.startswith('test_') and m not in exclude for m in vars(cls)):
            continue
        attrs = dict(exclude, __module__=namespace['__name__'], protocol=protocol)
        namespace[name] = getattr(pytest.mark, marker)(type(name, (Scenario, cls), attrs))
