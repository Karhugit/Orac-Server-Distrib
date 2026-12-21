#!/bin/bash
cd "$(dirname "$0")"

echo "============================================"
echo "  Orac Server Launcher"
echo "============================================"
echo
echo "Tip: If you get a permission error, run: chmod +x start_server.sh"
echo

run_orac_loop() {
    export ORAC_LAUNCHER_LOOP=1
    # Limit glibc malloc arenas to reduce RSS retention on Linux / Raspberry Pi
    export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"
    while true; do
        echo "Checking for updated dependencies..."
        venv/bin/pip install -q -r requirements.txt
        echo "Starting Orac Server..."
        venv/bin/python -W ignore::SyntaxWarning run_server.py
        EXIT_CODE=$?
        if [ $EXIT_CODE -eq 42 ]; then
            echo ""
            echo "Restarting Orac Server after update..."
            echo ""
            sleep 2
            continue
        fi
        exit $EXIT_CODE
    done
}

# Check if venv exists
if [ -f "venv/bin/python" ]; then
    run_orac_loop
fi

echo "First run detected - setting up environment..."
echo

# Find Python
PYTHON_CMD=""
if command -v python3 &> /dev/null; then
    PYTHON_CMD="python3"
elif command -v python &> /dev/null; then
    PYTHON_CMD="python"
else
    echo "ERROR: Python not found. Please install Python 3.8+"
    echo "  Ubuntu/Debian: sudo apt install python3 python3-venv python3-pip"
    echo "  Fedora:        sudo dnf install python3"
    echo "  macOS:         brew install python3"
    exit 1
fi

echo "Found Python: $PYTHON_CMD"
$PYTHON_CMD --version
echo

# Create virtual environment
echo "Creating virtual environment..."
$PYTHON_CMD -m venv venv
if [ $? -ne 0 ]; then
    echo "ERROR: Failed to create virtual environment."
    echo "You may need to install python3-venv:"
    echo "  sudo apt install python3-venv"
    exit 1
fi
echo "Virtual environment created successfully."
echo

# Upgrade pip first to avoid install failures on older pip versions
echo "Upgrading pip..."
venv/bin/python -m pip install --upgrade pip --quiet

# Install requirements
echo "Installing dependencies..."
venv/bin/pip install -r requirements.txt
if [ $? -ne 0 ]; then
    echo "ERROR: Failed to install dependencies."
    echo "Try running: sudo apt install python3-dev build-essential"
    exit 1
fi
echo "Dependencies installed successfully."
echo

# Check for config.json
if [ ! -f "config.json" ]; then
    if [ -f "config.example.json" ]; then
        echo "Copying config.example.json to config.json..."
        cp config.example.json config.json
        echo
        echo "NOTE: Default API keys are pre-configured in config.json."
        echo "      You can customise them at any time by editing config.json."
        echo
    fi
fi

echo "Setup complete!"
echo

# Start server
run_orac_loop
