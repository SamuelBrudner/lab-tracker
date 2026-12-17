"""Run as the image's command, with its normal entrypoint and no Docker init."""

import os
import subprocess
import sys
import time


def main() -> None:
    if os.geteuid() == 0:
        raise SystemExit("The application command ran as root.")

    # The short-lived parent exits without waiting on its child. The image
    # must collect the orphan while the application process remains alive.
    orphan = int(
        subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import os\nchild = os.fork()\nif child: print(child)",
            ],
            text=True,
            timeout=10,
        )
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(orphan, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise SystemExit("An exited child was still present five seconds after its parent exited.")


if __name__ == "__main__":
    main()
