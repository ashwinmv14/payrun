"""Entry point: the PayRun executor agent."""

import os

os.environ["PAYRUN_ROLE"] = "executor"

from server import main  # noqa: E402  (the role must be set before the server module loads)

if __name__ == "__main__":
    main()
