#!/usr/bin/env python3
"""Entry point: python main.py [setup|check-ai|demo|calibrate|run]"""
import sys

from masked_love_ai.cli import main

if __name__ == "__main__":
    sys.exit(main())
