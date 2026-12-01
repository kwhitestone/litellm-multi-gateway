import copy
import json

from fastapi import HTTPException
from openai import AsyncOpenAI

from client import consume
from client_wire import USAGE
from manage.subscription_owner import request_options


TOOL = {'type': 'web_search', 'external_web_access': True, 'search_content_types': ['text', 'image']}
CALL = {'type': 'web_search_call', 'id': 'ws_fixture', 'status': 'completed',
        'action': {'type': 'search', 'query': 'Python release', 'queries': ['Python release']}}
CITATION = {'type': 'url_citation', 'url': 'https://www.python.org/downloads/release/python-3140/',
            'title': 'Python release', 'start_index': 0, 'end_index': 7}
MESSAGE = {'type': 'message', 'id': 'msg_search', 'role': 'assistant', 'status': 'completed',
           'content': [{'type': 'output_text', 'text': 'October', 'annotations': [CITATION]}]}


def schema_check():
    valid = {'input': [CALL, MESSAGE], 'tools': [TOOL], 'stream': True, 'store': False}
    assert request_options(valid) == valid
    for tool in ({'type': 'web_search'}, dict(TOOL, external_web_access=False)):
        assert request_options(dict(valid, tools=[tool]))['tools'] == [tool]
    invalid = [
        dict(valid, tools=[dict(TOOL, api_base='https://invalid.example')]),
        dict(valid, tools=[dict(TOOL, external_web_access='true')]),
        dict(valid, tools=[dict(TOOL, search_content_types=['video'])]),
        dict(valid, tools=[dict(TOOL, search_content_types='text')]),
        dict(valid, tools=[{'type': 'custom', 'name': 'apply_patch'}]),
        dict(valid, tools=[{'type': 'web_search_preview'}]),
        dict(valid, input=[dict(CALL, private='unexpected')]),
        dict(valid, input=[dict(CALL, action={'type': 'unknown', 'url': 'https://example.org'})]),
        dict(valid, input=[dict(CALL, action={'type': 'search', 'queries': [1]})]),
        dict(valid, input=[dict(CALL, action={'type': 'search', 'query': 'x', 'api_key': 'fixture'})]),
    ]
    for change in ({'type': 'file_citation'}, {'start_index': True}, {'url': 'file:///etc/passwd'},
                   {'api_key': 'fixture'}):
        message = copy.deepcopy(MESSAGE)
        message['content'][0]['annotations'] = [dict(CITATION, **change)]
        invalid.append(dict(valid, input=[message]))
    for request in invalid:
        try:
            request_options(request)
        except HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError('unsupported search option accepted')
    print('CHECK search_strict_schema', flush=True)


async def frames(request):
    active = {'id': 'resp_fixture', 'object': 'response', 'created_at': 123, 'model': request['model'],
              'status': 'in_progress', 'output': []}
    final = dict(active, status='completed', usage=USAGE)
    events = [('response.created', {'response': active}),
              ('response.output_item.added', {'output_index': 0, 'item': CALL}),
              ('response.web_search_call.in_progress', {'output_index': 0, 'item_id': CALL['id']}),
              ('response.web_search_call.searching', {'output_index': 0, 'item_id': CALL['id']}),
              ('response.web_search_call.completed', {'output_index': 0, 'item_id': CALL['id']}),
              ('response.output_item.done', {'output_index': 0, 'item': CALL}),
              ('response.output_item.added', {'output_index': 1, 'item': MESSAGE}),
              ('response.output_text.delta', {'output_index': 1, 'content_index': 0,
                                               'item_id': MESSAGE['id'], 'delta': 'October'}),
              ('response.output_text.annotation.added', {'output_index': 1, 'content_index': 0,
                   'item_id': MESSAGE['id'], 'annotation_index': 0, 'annotation': CITATION}),
              ('response.output_item.done', {'output_index': 1, 'item': MESSAGE}),
              ('response.completed', {'response': final})]
    for sequence, (kind, fields) in enumerate(events):
        yield ('data: ' + json.dumps(dict(fields, type=kind, sequence_number=sequence)) + '\n\n').encode()


async def check(app, keys, model, bodies):
    schema_check()
    for label in ('lbw-key', 'djq-key', 'wyl-key'):
        sdk = AsyncOpenAI(api_key=keys[label], base_url='http://fixture/v1', http_client=app, max_retries=0)
        request = {'model': model, 'input': [{'role': 'user', 'content': 'Search Python release'}], 'tools': [TOOL]}
        events = await consume(sdk, **request)
        assert bodies[-1].request['tools'] == [TOOL]
        assert any(event.type == 'response.web_search_call.searching' for event in events)
        output = events[-1].response.output
        assert output[0].model_dump(exclude_none=True) == CALL
        assert output[1].content[0].annotations[0].model_dump(exclude_none=True) == CITATION
        request['input'] += [entry.model_dump(exclude_none=True) for entry in output]
        replay = await consume(sdk, **request)
        assert replay[-1].type == 'response.completed'
        assert bodies[-1].request['input'][-2:] == request['input'][-2:]
    print('CHECK search_native_transform_sse_citations_three_keys_replay', flush=True)


if __name__ == '__main__':
    schema_check()
