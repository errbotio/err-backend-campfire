err-backend-campfire
====================

*This is a [Campfire](https://campfirenow.com/) backend plugin for [Errbot](https://errbot.io/).*

Requires Python 3.12 or newer and Errbot 6.1+.


Installation
------------

### Using `pip` (entry point package)

```bash
pip install git+https://github.com/errbotio/err-backend-campfire.git
```

Errbot will automatically discover the backend via the `errbot.backend_plugins` entry point.

### Using `BOT_EXTRA_BACKEND_DIR` (local checkout)

```bash
git clone https://github.com/errbotio/err-backend-campfire.git
pip install -r err-backend-campfire/requirements.txt
```

Then point Errbot to the backend package directory in your `config.py`:

```python
BACKEND = "Campfire"
BOT_EXTRA_BACKEND_DIR = "/path/to/err-backend-campfire/src/err_backend_campfire"
```


Configuration & Usage
---------------------

Set `BACKEND`, `BOT_IDENTITY`, `CHATROOM_PRESENCE`, and `BOT_ADMINS` in your Errbot `config.py`:

```python
BACKEND = "Campfire"

BOT_IDENTITY = {
    "subdomain": "yatta",
    "username": "errbot@example.com",
    "password": "changeme",
    # Optional: authenticate directly with a Campfire API token instead of username/password
    # "token": "your-api-auth-token",
    # Optional: set to False to disable HTTPS (defaults to True)
    # "ssl": True,
}

CHATROOM_PRESENCE = ("General",)

# BOT_ADMINS uses the full Campfire user name
BOT_ADMINS = ("Guillaume Binet",)
```

Campfire is room-based and does not support direct messages; replies are sent to the active room.
`CHATROOM_RELAY` is unsupported by this backend and should be left empty.


Testing & Development
---------------------

Requires Python 3.12 or newer.

1. Create a virtual environment and install the backend with development dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install ".[dev]"
   ```

2. Run the test suite:

   ```bash
   pytest -v
   ```

3. Run linting, import sorting, and formatting checks (or install the git pre-commit hook):

   ```bash
   ruff check .
   ruff format --check .
   ```

   To run checks automatically before every commit:

   ```bash
   pre-commit install
   pre-commit run --all-files
   ```
