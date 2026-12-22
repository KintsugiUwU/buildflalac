#!/bin/bash
# Compiles the app's sources with tests/Tests.swift and runs them against dev/fake-engine.
set -euo pipefail
cd "$(dirname "$0")"
WORK=$(mktemp -d)
swiftc -swift-version 6 -parse-as-library -D FLALAC_TESTS \
    -target arm64-apple-macos13.0 -sdk "$(xcrun --sdk macosx --show-sdk-path)" \
    -framework SwiftUI -framework AppKit -framework Security -framework UserNotifications \
    -o "$WORK/tests" Sources/*.swift tests/Tests.swift
export FLALAC_ENGINE=$PWD/dev/fake-engine FLALAC_FAKE_SCENARIO_FILE=$WORK/scenario FLALAC_FAKE_SECONDS=1
export FLALAC_TEST_FOLDER=$WORK
"$WORK/tests"
