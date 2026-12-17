"""Replay the read-only arm detector on recorded Orin DDS frames without a robot."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'client/core'))
from g1_recorder import Recorder


class Replay(Recorder):
    def __init__(self, folder):
        self.counts = Counter()
        self.t = None
        super().__init__(folder, 'replay')
        # No worker is needed during synchronous replay.
        self.close()

    def record(self, event, **fields):
        if self.t is None:
            return
        self.counts[event] += 1
        if event == 'arm_stall_suspect':
            stamp = datetime.fromtimestamp(self.t/1e9).isoformat(timespec='milliseconds')
            print(json.dumps(dict(archive_time=stamp, event=event, **fields),ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    args = parser.parse_args()
    with tarfile.open(args.archive) as ar, tempfile.TemporaryDirectory() as tmp:
        current = None
        files = [m for m in ar if m.isfile() and Path(m.name).name.startswith('g1-orin-')
                 and m.name.endswith('.jsonl')]
        for f in sorted(files,key=lambda m:(str(Path(m.name).parent),int(Path(m.name).name.split('-')[-1].split('.')[0]))):
            folder = str(Path(f.name).parent)
            if current != folder:
                current = folder
                detector = Replay(Path(tmp)/('run-'+str(f.offset)))
                print('run',folder)
            with ar.extractfile(f) as data:
                for line in data:
                    if b'"arm_command"' not in line and b'"arm_joint_state"' not in line:
                        continue
                    row = json.loads(line)
                    if row['event'] == 'topic':
                        detector.t = row['wall_ns']
                        detector._compare(row)
                        detector._arm_observe(row)


if __name__ == '__main__':
    main()
