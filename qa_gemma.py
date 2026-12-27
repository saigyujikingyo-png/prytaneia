"""Keep the retired command from exercising a different model under its old name."""

import argparse

from office_models import RETIRED_NOTICE


def main():
    argparse.ArgumentParser(description=__doc__).error(
        RETIRED_NOTICE + " Use qa_profile.py --profile glimmer."
    )


if __name__ == "__main__":
    main()
