"""Download the PDF parser's layout and table models now, so the first ingestion does not stall.

Docling fetches its models from the HuggingFace hub on first use into HF_HOME (a volume in production). The
installer runs this once while the host still has internet access; afterwards ingestion needs none.

    python -m src.cli.warmup
"""

import logging
import sys


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from docling.datamodel.base_models import InputFormat
    from src.services.pdf_parser.factory import make_pdf_parser_service

    service = make_pdf_parser_service()
    service.docling_parser._converter.initialize_pipeline(InputFormat.PDF)
    print("PDF parser models are ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
