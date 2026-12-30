"""Shared M4 scenarios. Protocol modules build and validate native wire objects."""
import base64
import json
import os
from datetime import datetime, timezone
import time

import httpx
import pytest

import helpers
from native_parity import NativeChecks, ScenarioRejection
from image_tools import FIXTURES_DIR, make_png_base64

MODES = pytest.mark.parametrize('stream', [False, True], ids=['json', 'sse'])
PROMPT = 'Reply only with the word hello.'
IMAGE_URL = 'https://filecdn.minimax.chat/public/fe9d04da-f60e-444d-a2e0-18ae743add33.jpeg'
VIDEO_URL = 'https://filecdn.minimax.chat/public/ee8c1648-21f1-41b7-8397-65022d22ffe5.mp4'
SCHEMA = {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']}


def string(value):
    assert isinstance(value, str) and value.strip(), repr(value)
    return value


def count(value):
    assert type(value) is int and value >= 0, repr(value)
    return value


def events(lines):
    name, data, done = '', [], False
    for line in lines:
        if line.startswith(':'):
            continue
        if line:
            key, _, val = line.partition(':')
            if key == 'event':
                name = val.lstrip()
            elif key == 'data':
                data.append(val.lstrip())
            continue
        if data:
            assert not done, 'data after [DONE]'
            raw = '\n'.join(data)
            if raw == '[DONE]':
                done = True
            else:
                event = json.loads(raw)
                assert isinstance(event, dict) and string(event.get('type'))
                assert not name or name == event['type'], (name, event['type'])
                assert event['type'] not in ('error', 'response.failed'), event
                yield event
        name, data = '', []
    assert not data, 'unterminated SSE frame'


class NativeCases(NativeChecks):
    headers = {}

    def output_tokens(self, usage, payload):
        tokens = count(usage['output_tokens'])
        limit = payload[self.limit]
        # 06_07: an explicit integer zero may be accepted as the provider default.
        if type(limit) is not int or limit != 0:
            assert tokens <= limit
        return tokens

    def send(self, payload, *, negative=False, scenario=False, timeout=helpers.TIMEOUT):
        payload = {'model': helpers.MODEL, **payload}
        stream = payload.get('stream', False)
        headers = {**self.headers, **helpers.OAI_HEADERS}
        url = helpers.BASE_URL.rstrip('/') + os.getenv(self.path_var, self.path)
        raw = json.dumps(payload, ensure_ascii=False).encode()
        start = time.monotonic()
        log = dict(ts=datetime.now(timezone.utc).isoformat(), case_id=helpers._current_case_id(), endpoint=self.path, url=url,
                   stream=stream, request=payload)
        try:
            with httpx.stream('POST', url, headers=headers, content=raw, timeout=timeout) as r:
                log.update(status=r.status_code, trace_id=helpers._extract_trace_id(r.headers, None, None))
                if r.status_code != 200 or negative:
                    r.read()
                    log['response'] = r.text[:1500]
                    if scenario and r.status_code in (400, 413, 415, 422):
                        try:
                            reason = r.json()
                        except ValueError:
                            reason = {'_raw': log['response']}
                        raise ScenarioRejection(r.status_code, reason, log['trace_id'])
                    assert negative and r.status_code in (400, 413, 415, 422), (r.status_code, log['response'])
                    err = r.json()['error']
                    assert isinstance(err, dict) and string(err.get('message'))
                    return err
                mime = r.headers.get('content-type', '').split(';')[0].strip().lower()
                if stream:
                    assert mime == 'text/event-stream', mime
                    log['chunks'] = []
                    log['chunks'].extend(events(r.iter_lines()))
                    body = self.assemble(log['chunks'])
                else:
                    assert mime == 'application/json', mime
                    r.read()
                    body = r.json()
                log['response'] = body
                log['trace_id'] = log['trace_id'] or body.get('id')
                self.validate(body, payload)
                return (body, log['trace_id']) if scenario else body
        except ScenarioRejection:
            # The scenario decides whether this response is an expected rejection.
            raise
        except Exception as exc:
            log['error'] = str(exc)[:500]
            if hasattr(exc, "add_note"):
                exc.add_note(f"{self.path} trace_id={log.get('trace_id')}")
            raise
        finally:
            log['elapsed_ms'] = round((time.monotonic() - start) * 1000)
            helpers._write_log_line(log)

    def answer(self, stream, **kwargs):
        payload = self.build(**kwargs)
        if stream is not None:
            payload['stream'] = stream
        body = self.send(payload)
        assert not self.truncated(body), 'unexpected output truncation'
        assert string(self.text(body))
        return body

    @pytest.mark.text
    @pytest.mark.parametrize('stream', [None, False, True], ids=['omitted', 'json', 'sse'])
    def test_01_text_envelope(self, stream):
        self.answer(stream)

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('prompt', ['请用一句话介绍月亮。', 'Repeat: café 🌏', 'Return JSON with key x and value 1.'])
    def test_02_text_parts(self, stream, prompt):
        body = self.answer(stream, prompt=prompt, parts=True)
        assert '\ufffd' not in self.text(body)

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('turns', [1, 5, 50])
    def test_03_history(self, stream, turns):
        history = [dict(role=role, content=f'{role} turn {i}') for i in range(turns)
                   for role in ('user', 'assistant')]
        self.answer(stream, history=history, system='Answer briefly.')

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'max'])
    def test_04_reasoning(self, stream, effort):
        self.answer(stream, effort=effort, prompt='Compute 23 times 47 and answer briefly.')

    @pytest.mark.text
    @MODES
    def test_05_output_budget(self, stream):
        p = self.build(prompt='Write a 2000 word essay about physics.')
        p.update(stream=stream, **{self.limit: 16})
        body = self.send(p)
        assert self.truncated(body), body.get('stop_reason') or body.get('status')

    @pytest.mark.text
    @pytest.mark.parametrize('budget', [256000, 262144])
    def test_06_max_budget(self, budget):
        p = self.build()
        p[self.limit] = budget
        assert string(self.text(self.send(p)))

    @pytest.mark.text
    @pytest.mark.parametrize('bad', ['missing_input', 'wrong_role', 'invalid_tool'])
    def test_07_invalid_request(self, bad):
        p = self.build()
        if bad == 'missing_input':
            del p[self.input_key]
        elif bad == 'wrong_role':
            p[self.input_key][0]['role'] = 'unknown_role'
        else:
            p['tools'] = [{'name': 42}]
        self.send(p, negative=True)

    @pytest.mark.text
    @pytest.mark.probabilistic
    @MODES
    @pytest.mark.parametrize('value', [{'enum': ['hello', 'world']}, {'type': 'integer'},
                                      {'type': 'array', 'items': {'type': 'string'}}, SCHEMA],
                             ids=['enum', 'integer', 'array', 'nested'])
    def test_10_tool_schema(self, stream, value):
        schema = {'type': 'object', 'properties': {'value': value}, 'required': ['value']}
        body = self.send(dict(self.build(prompt='Call echo with a valid value.', schema=schema), stream=stream))
        calls = self.calls(body)
        assert calls, "no call observed for requested schema"
        for _, name, args in calls:
            assert name == 'echo' and isinstance(args, dict) and 'value' in args
            import jsonschema
            jsonschema.validate(args, schema)

    @pytest.mark.text
    @pytest.mark.probabilistic
    @MODES
    def test_11_tool_roundtrip(self, stream):
        p = dict(self.build(prompt='Call echo once with text hello, then reply with the echoed result.', schema=SCHEMA), stream=stream)
        first = self.send(p)
        calls = self.calls(first)
        assert calls and all(name == 'echo' and args.get('text') == 'hello' for _, name, args in calls)
        self.replay(p, first, calls)
        assert string(self.text(self.send(p)))

    @pytest.mark.image
    @MODES
    @pytest.mark.parametrize('fmt', ['png', 'jpeg', 'webp', 'gif', 'url'])
    def test_12_image_formats(self, stream, fmt):
        url = IMAGE_URL if fmt == 'url' else getattr(helpers, fmt + '_base64')()
        self.answer(stream, media=[('image', url, {})], prompt='Describe the picture briefly.')

    @pytest.mark.image
    @MODES
    @pytest.mark.parametrize('size', [(64, 64), (672, 672), (1920, 1080), (1080, 1920)])
    @pytest.mark.parametrize('detail', ['low', 'default', 'high'])
    def test_13_image_resolution(self, stream, size, detail):
        self.answer(stream, media=[('image', make_png_base64(*size), {'detail': detail})])

    @pytest.mark.image
    @MODES
    @pytest.mark.parametrize('n', [2, 3, 10])
    def test_14_multiple_images(self, stream, n):
        self.answer(stream, media=[('image', helpers.png_base64(), {})] * n, effort='low')

    @pytest.mark.image
    @MODES
    def test_15_corrupt_image(self, stream):
        self.send(dict(self.build(media=[('image', helpers.corrupted_base64(), {})]), stream=stream), negative=True)

    @pytest.mark.video
    @MODES
    @pytest.mark.parametrize('source', ['base64', 'url', 'mixed', 'two_videos'])
    def test_16_video(self, stream, source):
        media = [('video', VIDEO_URL if source == 'url' else helpers.mp4_base64(), {})]
        if source == 'mixed':
            media.insert(0, ('image', helpers.png_base64(), {}))
        if source == 'two_videos':
            media *= 2
        self.answer(stream, media=media, prompt='Describe the scene in one sentence.')

    @pytest.mark.video
    @MODES
    @pytest.mark.parametrize('fps', [0.2, 1, 2, 5])
    @pytest.mark.parametrize('detail', ['low', 'default', 'high'])
    def test_17_video_sampling(self, stream, fps, detail):
        clip = FIXTURES_DIR / 'm3_test_videos' / '12s_real.mp4'
        data = 'data:video/mp4;base64,' + base64.b64encode(clip.read_bytes()).decode()
        self.answer(stream, media=[('video', data, {'fps': fps, 'detail': detail})])

    @pytest.mark.video
    @MODES
    @pytest.mark.parametrize('fps', [-1, 0.1, 5.1])
    def test_18_invalid_video_fps(self, stream, fps):
        p = self.build(media=[('video', helpers.mp4_base64(), {'fps': fps})])
        self.send(dict(p, stream=stream), negative=True)

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('kind', ['unicode', 'long', 'code'])
    def test_19_system_context(self, stream, kind):
        system = {'unicode': '简明回答。🌐', 'long': 'Context for review. ' * 4096,
                  'code': 'Return a single line of Python.'}[kind]
        self.answer(stream, system=system, prompt='Print hello.')

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('field,value', [('temperature', 1), ('top_p', 0.95)])
    def test_20_sampling(self, stream, field, value):
        p = dict(self.build(), stream=stream)
        p[field] = value
        assert string(self.text(self.send(p)))

    @pytest.mark.text
    @MODES
    @pytest.mark.parametrize('n', [1, 5, 128])
    def test_21_tool_pool(self, stream, n):
        p = dict(self.build(schema=SCHEMA), stream=stream, tool_choice=self.auto)
        p['tools'] += [dict(p['tools'][0], name=f'echo_{i}') for i in range(1, n)]
        body = self.send(p)
        assert self.calls(body) or string(self.text(body))

    @pytest.mark.image
    @MODES
    def test_22_image_followup(self, stream):
        p = dict(self.build(media=[('image', helpers.png_base64(), {})], prompt='What color is this?'), stream=stream)
        first = self.send(p)
        self.followup(p, first, 'Repeat that color.')
        assert string(self.text(self.send(p)))

    @pytest.mark.image
    @pytest.mark.probabilistic
    @MODES
    def test_23_image_tool(self, stream):
        p = self.build(media=[('image', helpers.png_base64(), {})], schema=SCHEMA,
                       prompt='Call echo with text set to the dominant color.', effort='low')
        calls = self.calls(self.send(dict(p, stream=stream)))
        assert calls and all(name == 'echo' and string(args.get('text')) for _, name, args in calls)

    @pytest.mark.video
    @MODES
    def test_24_video_followup(self, stream):
        p = dict(self.build(media=[('video', helpers.mp4_base64(), {})], prompt='Describe this video.'), stream=stream)
        first = self.send(p)
        self.followup(p, first, 'Summarize in five words.')
        assert string(self.text(self.send(p)))
