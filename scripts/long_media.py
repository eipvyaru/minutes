from pathlib import Path
import subprocess
import time

from media_service.processing import Tools, process_media

root = Path('/scratch/long-media')
root.mkdir(parents=True, exist_ok=True)
source = root / 'two-hours.mp3'
if not source.exists():
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=440:sample_rate=16000', '-t', '7198',
                    '-c:a', 'libmp3lame', '-b:a', '64k', str(source)], check=True)
start = time.monotonic()
metadata, segments = process_media(source, root, Tools(), lambda: False)
print({'duration_ms': metadata['duration_ms'], 'segments': len(segments),
       'elapsed_seconds': round(time.monotonic() - start, 1),
       'max_segment_bytes': max(s['bytes'] for s in segments)})
assert metadata['duration_ms'] >= 7_190_000
assert all(s['bytes'] <= 8 * 1024 * 1024 for s in segments)
