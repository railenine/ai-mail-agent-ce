import runpy
from pathlib import Path


def test_learning_default_and_existing_provider_consent():
    prepare = Path(__file__).resolve().parents[1] / "deploy/hermes-mail/prepare.py"
    configure = runpy.run_path(str(prepare))["learning_environment"]
    base = b"OWNER_SETTING=1\n"
    enabled = base + b"HERMES_BACKGROUND_LEARNING_ENABLED=true\n"
    opted_out = base + b"export HERMES_BACKGROUND_LEARNING_ENABLED=false\r\n"
    assert configure(base, fresh_profile=False, enable=False) == base
    disabled = base + b"HERMES_BACKGROUND_LEARNING_ENABLED=false\n"
    assert configure(base, fresh_profile=True, enable=False) == disabled
    assert configure(base, fresh_profile=True, enable=True) == enabled
    assert configure(enabled, fresh_profile=True, enable=False) == enabled
    assert configure(disabled, fresh_profile=False, enable=False) == disabled
    assert configure(opted_out, fresh_profile=True, enable=False) == opted_out
    assert configure(base, fresh_profile=False, enable=True) == enabled
    assert configure(enabled, fresh_profile=False, enable=True) == enabled
    assert configure(opted_out, fresh_profile=False, enable=True).splitlines() == enabled.splitlines()
