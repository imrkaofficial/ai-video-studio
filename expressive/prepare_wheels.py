"""Build explicitly modified local wheels; retain upstream code and licenses."""
from pathlib import Path
import subprocess, sys, re
from email.parser import BytesParser
from email.policy import compat32
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

rules = {
    'chatterbox-tts': {
        'gradio': None,
        'torch': 'torch==2.10.0',
        'torchaudio': 'torchaudio==2.10.0',
        'transformers': 'transformers==5.10.0',
        'diffusers': 'diffusers==0.38.0',
        'safetensors': 'safetensors>=0.8.0-rc.0,<1.0.0',
    },
    's3tokenizer': {
        'pre-commit': None,
    },
}

for name, version in [('chatterbox-tts','0.1.7'), ('s3tokenizer','0.3.0')]:
    root = Path('/tmp/upstream') / name
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable,'-m','pip','download','--no-deps','--only-binary=:all:','-d',str(root),f'{name}=={version}'],check=True)
    wheel, = root.glob('*.whl')
    subprocess.run([sys.executable,'-m','wheel','unpack',str(wheel),'-d',str(root)],check=True)
    folder, = [p for p in root.iterdir() if p.is_dir()]
    metadata, = folder.glob('*.dist-info/METADATA')
    msg = BytesParser(policy=compat32).parsebytes(metadata.read_bytes())
    requirements = msg.get_all('Requires-Dist', [])
    del msg['Requires-Dist']
    seen = set()
    for value in requirements:
        key = canonicalize_name(Requirement(value).name)
        if key not in rules[name]:
            msg['Requires-Dist'] = value
        elif key not in seen and rules[name][key] is not None:
            msg['Requires-Dist'] = rules[name][key]
        if key in rules[name]: seen.add(key)
    if seen != set(rules[name]): raise RuntimeError(f'Unexpected upstream metadata: {name}: {seen}')
    metadata.write_bytes(msg.as_bytes())
    subprocess.run([sys.executable,'-m','wheel','pack',str(folder),'-d','/wheels'],check=True)
