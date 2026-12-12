"""Run the synthetic baseline and four Neo ablations."""

import asyncio
import json

from neo.metrics.benchmark import synthetic

if __name__ == "__main__":
    print(json.dumps(asyncio.run(synthetic()), indent=2))
