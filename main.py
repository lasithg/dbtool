#!/usr/bin/env python3
"""Entry point for running dbtool without installing it.

Usage:
    python main.py --help
    python main.py clone prod appdb staging
"""

from dbtool.cli import main

if __name__ == "__main__":
    main()
