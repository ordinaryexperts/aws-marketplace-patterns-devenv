#!/usr/bin/env bash

set -euo pipefail

cd /code/cdk
cdk synth > /code/test/main-test/template.yaml
cd /code/test/main-test
taskcat lint
