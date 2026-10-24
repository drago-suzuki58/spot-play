#!/bin/bash
set -euo pipefail

dnf install -y "java-$JAVA_VERSION-amazon-corretto-headless"
