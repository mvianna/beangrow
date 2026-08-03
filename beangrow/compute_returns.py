#!/usr/bin/env python3
"""Calculate my true returns, including dividends and real costs.
"""

__copyright__ = "Copyright (C) 2020  Martin Blais"
__license__ = "GNU GPLv2"

from os import path
import argparse
import datetime
import logging
import os
from pathlib import Path

from beancount import loader
from beancount.core import getters
from beancount.core import prices

from beangrow import investments
from beangrow import reports
from beangrow import config as configlib
from beangrow import configure
from beangrow.config_new import load_reporting_config, render_output_dir

# from icecream import ic


def emit_progress(message: str) -> None:
    """Print a concise progress message for long-running stages, and mirror
    it into the log file so it's visible alongside the debug trace."""
    print(f"INFO: {message}")
    logging.info(message)


def setup_logging(output_dir: str, verbosity: int) -> Path:
    """Configure root logging.

    Console output respects -v/-vv (WARNING / INFO / DEBUG), but the
    beangrow.log file written into output_dir always captures full DEBUG
    detail regardless of verbosity flags, so a run can be inspected after
    the fact (e.g. why an exercise transaction wasn't split, or how a
    transaction's cash flows were derived) without having to know in
    advance that -vv was needed.
    """
    console_level = {0: logging.WARNING, 1: logging.INFO}.get(verbosity, logging.DEBUG)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter("%(levelname)-8s %(message)s"))
    root_logger.addHandler(console_handler)

    log_path = Path(output_dir).resolve() / "beangrow.log"
    file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s [%(module)s:%(funcName)s:%(lineno)d] %(message)s"))
    root_logger.addHandler(file_handler)

    # Silence noisy third-party debug chatter that would otherwise drown out
    # our own DEBUG-level trace in the log file.
    logging.getLogger("matplotlib.font_manager").setLevel(logging.WARNING)

    return log_path


def _load_ledger_via_beancount_loader(ledger_path: str):
    """Superseded by LedgerIndex.load_ledger() below. Kept for diff visibility; not called."""
    entries, _, options_map = loader.load_file(ledger_path)
    accounts = getters.get_accounts(entries)
    dcontext = options_map['dcontext']
    return entries, accounts, dcontext


def main():
    """Top-level function."""
    parser = argparse.ArgumentParser(description=__doc__.strip())

    parser.add_argument('ledger',
                        help="Beancount ledger file")
    parser.add_argument('config', nargs='?',
                        help='Configuration for accounts and reports (optional, will infer if not provided).')
    parser.add_argument('output', nargs='?',
                        help="Output directory (optional, uses returns_reporting.toml if available).")

    parser.add_argument('filter_reports', nargs='*',
                        help="Optional names of specific subset of reports to analyze.")

    parser.add_argument('-v', '--verbose', action='count', default=0,
                        help=("Increase console verbosity: -v for INFO, -vv for DEBUG. "
                              "The full DEBUG trace is always written to "
                              "<output>/beangrow.log regardless of this flag."))

    parser.add_argument('-d', '--days-price-threshold', action='store', type=int,
                        default=5,
                        help="The number of days to tolerate price latency.")

    parser.add_argument('-e', '--end-date', action='store',
                        type=datetime.date.fromisoformat,
                        help="The end date to compute returns up to.")

    parser.add_argument('--pdf', '--pdfs', action='store_true',
                        help="Render as PDFs. Default is HTML directories.")

    parser.add_argument('-j', '--parallel', action='store_true',
                        help="Run report generation concurrently.")

    parser.add_argument('-E', '--check-explicit-flows', action='store_true',
                        help=("Enables comparison of the general categorization method "
                              "with the explicit one with specialized explicit  handlers "
                              "per signature."))

    args = parser.parse_args()
    # Temporary debug prints
    # print(f"DEBUG args: {args}")
    # print(f"DEBUG args.ledger: {args.ledger}")
    # print(f"DEBUG args.config: {args.config}")
    # print(f"DEBUG args.output: {args.output}")
    # print(f"DEBUG args.filter_reports: {args.filter_reports}")
    
    # Smart argument handling: check if second positional is a config file or output dir
    config_path = None
    output_dir = None
    filter_reports = []
    if args.config:
        # Check if it's a config file (exists and is file) or output dir (doesn't exist or is dir)
        candidate_path = Path(args.config)
        if candidate_path.is_file() and candidate_path.exists():
            config_path = args.config
            if args.output:
                output_dir = args.output
            filter_reports = args.filter_reports
        else:
            # Treat second positional as output dir
            output_dir = args.config
            if args.output:
                filter_reports = [args.output] + args.filter_reports
            else:
                filter_reports = args.filter_reports

    # Figure out end date.
    end_date = args.end_date or datetime.date.today()

    ledger_path = Path(args.ledger).resolve()

    # Load reporting config (TOML), from the beangrow package directory --
    # one config applies regardless of which ledger is being processed. This
    # doesn't need the parsed entries, so we can determine the output
    # directory -- and set up logging -- before loading the ledger itself.
    reporting_config = load_reporting_config()

    # Determine output directory
    if not output_dir:
        output_dir = render_output_dir(reporting_config.output_dir, ledger_path)

    os.makedirs(output_dir, exist_ok=True)
    log_path = setup_logging(output_dir, args.verbose)
    logging.info("Full debug trace is being written to: %s", log_path)

    # Load the ledger file.
    logging.info("Reading ledger: %s", args.ledger)
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "common_dashboards"))
    from ledger_index import LedgerIndex

    entries, _errors, options_map = LedgerIndex(args.ledger).load_ledger()
    accounts = getters.get_accounts(entries)
    # ic(accounts)
    dcontext = options_map['dcontext']

    # Load or infer config
    config = None
    if config_path and Path(config_path).exists():
        logging.info("Using provided config: %s", config_path)
        config = configlib.read_config(config_path, filter_reports, accounts)
    else:
        logging.info("No config provided, inferring automatically...")
        config = configure.infer_configuration(entries, options_map, None)

    # ic(config)
    emit_progress(
        "Prepared config with "
        f"{len(config.investments.investment)} investments and "
        f"{len(config.groups.group)} report groups."
    )
    with open(path.join(output_dir, "config.pbtxt"), "w") as efile:
        print(config, file=efile)

    # Extract data from the ledger.
    emit_progress("Extracting investment cash flows and balances...")
    account_data_map = investments.extract(
        entries, dcontext, config, end_date, args.check_explicit_flows,
        path.join(output_dir, "investments"), reporting_config)

    # Generate output reports.
    output_reports = path.join(output_dir, "groups")
    emit_progress("Generating report pages...")
    pricer = reports.generate_reports(account_data_map, config,
                                      prices.build_price_map(entries),
                                      end_date,
                                      output_reports,
                                      parallel=args.parallel, pdf=args.pdf)

    # Generate price reports.
    output_prices = path.join(output_dir, "prices")
    emit_progress("Generating price pages...")
    reports.generate_price_pages(account_data_map,
                                 prices.build_price_map(entries),
                                 output_prices)

    # Output required price directives (to be filled in the source ledger by
    # fetching prices).
    reports.write_price_directives(path.join(output_prices, "prices.beancount"),
                                   pricer, args.days_price_threshold)
    emit_progress("Done.")


if __name__ == '__main__':
    main()
