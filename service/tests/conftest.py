# Environment that the app reads at import time (app/config.py). Lives at the top of tests/
# so it applies to every test layer and runs before any test module imports the app.
import os

os.environ["GATEWAY_API_KEY"] = "sk-test"   # app/config.py refuses to import without a gateway key
os.environ["MODEL"] = "mock"                # tier routes and fallback only apply to mock models
os.environ["INJECTION_GUARD"] = "1"
