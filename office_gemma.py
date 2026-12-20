"""Backwards compatible launcher for the chosen Hestia model only."""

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
    office_models.launch(fixed=(office_models.GEMMA, prepare))


if __name__ == "__main__":
    main()
