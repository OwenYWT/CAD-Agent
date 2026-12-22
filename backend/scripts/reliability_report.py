"""Read a V2 submission cohort with the existing tenant-scoped application role."""
import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
from uuid import UUID

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import close_database
from app.services.reliability import reliability_report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant-id', required=True, type=UUID)
    parser.add_argument('--principal-id', required=True, type=UUID)
    parser.add_argument('--start', required=True, type=datetime.fromisoformat)
    parser.add_argument('--end', required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    try:
        result = await reliability_report(args.tenant_id, args.principal_id, args.start, args.end)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    finally:
        await close_database()


if __name__ == '__main__':
    asyncio.run(main())
