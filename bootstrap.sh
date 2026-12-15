#!/bin/bash

# Check if Python is installed
if ! command -v python3 &>/dev/null; then
    echo "Python not installed, please install Python before retrying."
    exit 1
else
    echo "Python is already installed, version: $(python3 --version)"
fi

# Check if uv is installed
if ! command -v uv &>/dev/null; then
    echo "uv not installed, please install uv before retrying."
    exit 1
else
    echo "uv is already installed, version: $(uv --version)"
fi

# Install project dependencies
if [ -f "pyproject.toml" ]; then
    echo "Installing project dependencies..."
    uv sync
else
    echo "No pyproject.toml file found, skipping dependency installation."
fi

config_not_set=false
if [ ! -f ".env" ]; then
    cp .env.example .env
    echo ".env file has been created, please edit the .env file and configure the related environment variables."
    config_not_set=true
fi

config_path="${CONFIG_PATH:-config.yaml}"
if [ ! -f "$config_path" ]; then
    cp config.example.yaml "$config_path" || exit 1
    echo "$config_path has been created. Configure the bot there and set its credentials in .env."
    config_not_set=true
fi

if [ "$config_not_set" = true ]; then
    echo "Please configure the related environment variables and try again."
    exit 1
fi

# 启动项目 / Start the project
echo "Starting the project..."

uv run main.py
