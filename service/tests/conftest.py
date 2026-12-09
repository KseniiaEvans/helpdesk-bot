# Environment that main.py needs at import time. Lives at the top of tests/ so it applies
# to every test layer and runs before any test module imports main.
import os

os.environ["GATEWAY_API_KEY"] = "sk-test"   # main.py refuses to import without a gateway key
os.environ["MODEL"] = "mock"                # tier routes and fallback only apply to mock models
os.environ["INJECTION_GUARD"] = "1"
