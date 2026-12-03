"""Interactive first-use setup, run in a terminal overlay."""
import subprocess
import sys


def setup(kilix: str, model: str, asset: str) -> int:
    # The content installer owns licence presentation and verifies the model.
    status = subprocess.call([kilix, 'models', 'install', asset])
    if status:
        return status
    answer = input(f'Allow microphone use and start dictation with {model}? [y/N] ')
    if answer.strip().lower() not in ('y', 'yes'):
        return 1
    return subprocess.call([kilix, 'stt', '--install', model, '--default', model, '--grant-consent'])


if __name__ == '__main__':
    try:
        code = setup(*sys.argv[1:])
        if code and code != 1:
            input('Setup stopped. Press Enter to close. ')
        sys.exit(code)
    except (EOFError, KeyboardInterrupt):
        sys.exit(1)
