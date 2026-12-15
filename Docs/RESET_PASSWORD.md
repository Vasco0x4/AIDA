# Reset a Forgotten Password

AIDA has no email-based reset: it runs locally and whoever runs it already has
shell access to the host. Recovery is one command.

> If you are **already logged in as an admin**, you don't need this page — reset
> any user's password from the **Users** page in the web UI.

## The easy way

```bash
aida reset-password
```

If there is only one account, it resets that one, prints a temporary password,
and forces a change at the next login. When several accounts exist it lists them
so you know what to pass, then:

```bash
aida reset-password <username>
```

## If the `aida` command isn't on your PATH

Run the same thing through Docker, from the project root (where
`docker-compose.yml` lives). This resets the **first** account, whatever it is
named — no need to guess `admin`:

```bash
docker compose exec backend python -c "
import secrets, string
from auth import hash_password
from database import SessionLocal
from models.user import User
db = SessionLocal()
u = db.query(User).order_by(User.id).first()
if u is None:
    print('No account exists yet - create one with the setup code (aida status).')
else:
    temp = 'Aida-' + ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    u.hashed_password = hash_password(temp)
    u.must_change_password = True
    db.commit()
    print('Reset', repr(u.username), '-> temporary password:', temp)
"
```

To target a specific user instead of the first one, replace
`.order_by(User.id).first()` with `.filter(User.username == 'alice').first()`.

## List all users

Useful when you can't remember the exact spelling of a username:

```bash
docker compose exec backend python -c "
from database import SessionLocal
from models.user import User
for u in SessionLocal().query(User).order_by(User.id).all():
    print(u.id, u.username, 'active=%s must_change=%s' % (u.is_active, u.must_change_password))
"
```

## Why no email reset?

- AIDA has no email password reset and runs on a single host; the `email` field is optional.
- Anyone who can run `docker compose exec` already has host access and can read
  the database, so a shell-based reset adds no new attack surface.
- A token table, expiry, rate limiting and secure delivery would be far more
  code, with no benefit on a local tool.

If you ever put AIDA behind a real domain (not recommended), front it with your
own SSO / reverse-proxy authentication instead of adding an email reset flow.
