"""Translate the agent's chat protocol to OpenAI's stateless Responses API.

Keep provider reasoning items with the original assistant tool turn; callers
still receive the same text/tool/usage interface used by other providers.
"""
from types import SimpleNamespace as NS


def request_from_chat(kwargs):
    model = kwargs['model']
    items = []
    for msg in kwargs['messages']:
        role = msg['role']
        if role == 'assistant' and msg.get('_responses_model') == model and msg.get('_responses_items'):
            items.extend(msg['_responses_items'])
            continue
        if role == 'tool':
            items.append({'type': 'function_call_output', 'call_id': msg['tool_call_id'],
                          'output': msg.get('content') or ''})
            continue
        content = msg.get('content')
        if isinstance(content, list):
            parts = []
            for part in content:
                if part['type'] == 'text':
                    parts.append({'type': 'output_text' if role == 'assistant' else 'input_text',
                                  'text': part['text']})
                elif part['type'] == 'image_url' and role != 'assistant':
                    image = part['image_url']
                    parts.append({'type': 'input_image', 'image_url': image['url'],
                                  'detail': image.get('detail', 'auto')})
                else:
                    raise ValueError(f"Unsupported Responses content: {part['type']}")
            content = parts
        if content:
            items.append({'role': role, 'content': content})
        for call in msg.get('tool_calls') or []:
            items.append({'type': 'function_call', 'call_id': call['id'],
                          'name': call['function']['name'], 'arguments': call['function']['arguments']})
    body = kwargs.get('extra_body') or {}
    result = {'model': model, 'input': items, 'store': False,
              'max_output_tokens': kwargs['max_tokens'],
              'reasoning': {'effort': body.get('reasoning_effort', 'medium')},
              'include': ['reasoning.encrypted_content']}
    if kwargs.get('tools'):
        result['tools'] = [{'type': 'function', **tool['function'], 'strict': False}
                           for tool in kwargs['tools']]
    fmt = kwargs.get('response_format')
    if fmt:
        result['text'] = {'format': {'type': 'json_object'} if fmt['type'] == 'json_object'
                          else {'type': 'json_schema', **fmt['json_schema'], 'strict': False}}
    return result


def as_chat_response(response):
    """Do not turn an incomplete/failed/refused response into a successful call."""
    output = [item.model_dump(mode='json', exclude_none=True) for item in response.output]
    calls = [NS(id=item['call_id'], function=NS(name=item['name'], arguments=item['arguments']))
             for item in output if item.get('type') == 'function_call']
    refused = any(part.get('type') == 'refusal' for item in output if item.get('type') == 'message'
                  for part in item.get('content', []))
    status = response.status
    reason = ('content_filter' if refused else 'length' if status == 'incomplete'
              else 'provider_' + str(status) if status != 'completed'
              else 'tool_calls' if calls else 'stop')
    usage = getattr(response, 'usage', None)
    normalized_usage = None if usage is None else NS(
        prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens,
        total_tokens=getattr(usage, 'total_tokens', None),
        prompt_tokens_details=getattr(usage, 'input_tokens_details', None))
    msg = NS(content=response.output_text or '', tool_calls=calls, responses_items=output)
    return NS(id=response.id, model=response.model, _request_id=getattr(response, '_request_id', ''),
              usage=normalized_usage, choices=[NS(message=msg, finish_reason=reason)])
