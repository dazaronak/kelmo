"""A kelmo/2 peer that answers two calls only after it has received both."""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from kelmo.core import wire  # noqa: E402


def send(header, body):
    view = memoryview(wire.encode(header, body))
    while view:
        view = view[os.write(sys.stdout.fileno(), view):]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--authority', required=True)
    parser.add_argument('--first-seen', required=True)
    options = parser.parse_args()
    reader = wire.FrameReader()
    pending = []

    while True:
        chunk = os.read(sys.stdin.fileno(), 65536)
        if not chunk:
            return
        for header, body in reader.feed(chunk):
            if header['kind'] == 'hello':
                send({'v': wire.VERSION, 'kind': 'hello', 'id': header['id'], 'body_type': 'json',
                      'protocols': ['kelmo/2'], 'operations': ['state.client_request']}, None)
                continue
            if header['kind'] != 'call':
                continue

            request = body['request']
            if request['op'] == 'hello':
                reply_body = {'protocol': 'kelmo-client/1', 'request_id': request['request_id'], 'ok': True,
                              'result': {'authority_id': options.authority,
                                         'operations': ['hello', 'search', 'capture']}}
                send(*wire.reply(header['id'], reply_body))
                continue

            pending.append((header, body))
            if len(pending) == 1:
                Path(options.first_seen).write_text('seen')
                continue
            if len(pending) != 2:
                continue

            for call_header, call_body in reversed(pending):
                request = call_body['request']
                reply_body = {'protocol': 'kelmo-client/1', 'request_id': request['request_id'], 'ok': True,
                              'result': {'echo': request['args']}}
                send(*wire.reply(call_header['id'], reply_body))
            pending.clear()


if __name__ == '__main__':
    main()
