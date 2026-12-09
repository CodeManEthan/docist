"""Run the real Docist app on a local port for the MCP server's tests.

Usage: python live_server.py <repo root> <port> <keys.json>

Sets up a fresh SQLite database with three accounts and writes their raw API
keys to <keys.json>:

    good      a verified free account with a live key
    limited   a verified free account that has used today's whole allowance
    revoked   a key that has been revoked

The working directory should be a scratch directory: the app makes its
uploads/, output/ and staging/ folders there.
"""
import json
import os
import sys


def main():
    root, port, keys_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    sys.path.insert(0, root)

    from models import ApiKey, Usage, User, db, utcnow
    from utils.metering import today
    import app as app_module

    app = app_module.app
    with app.app_context():
        db.create_all()
        keys = {}
        for name in ('good', 'limited', 'revoked'):
            user = User(email=f'{name}@example.test', verified_at=utcnow(), plan='free')
            user.set_password('correct horse battery staple')
            db.session.add(user)
            db.session.flush()
            raw, key = ApiKey.issue(user, 'mcp tests')
            keys[name] = raw
            if name == 'revoked':
                key.revoked_at = utcnow()
            if name == 'limited':
                db.session.add(Usage(subject=f'u:{user.id}', day=today(),
                                     count=app.config['LIMIT_FREE']))
        db.session.commit()

    tmp = keys_path + '.tmp'
    with open(tmp, 'w') as handle:
        json.dump(keys, handle)
    os.replace(tmp, keys_path)

    app.run(host='127.0.0.1', port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == '__main__':
    main()
