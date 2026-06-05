#!/bin/bash
# Install Money Monitor dependencies
echo "Installing dependencies..."
pip3 install robin_stocks python-dotenv requests --break-system-packages
echo ""
echo "Done. Run 'python3 money_monitor.py summary' to test."
