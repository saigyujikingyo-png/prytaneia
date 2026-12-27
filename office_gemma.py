"""Historical identifiers only. Do not route an old path or task to new weights."""

import argparse

import office_models

MODEL = office_models.GEMMA.repository
REVISION = office_models.GEMMA.revision
SERVED = office_models.GEMMA.served
ENTRY_SHA256 = office_models.GEMMA.entry_sha256


class GemmaChat(office_models.ProfileChat):
    def __init__(self, base):
        super().__init__(base, office_models.GEMMA.key)


def prepare(snapshot, port):
    return office_models.prepare(snapshot, port, office_models.GEMMA.key)


def main():
    argparse.ArgumentParser(description=__doc__).error(
        office_models.RETIRED_NOTICE + " Use office_models.py --profile glimmer."
    )


if __name__ == "__main__":
    main()
