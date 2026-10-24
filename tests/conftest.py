import sys
from pathlib import Path

# Terraformがアップロード・zip化するディレクトリに__pycache__を作らない
sys.dont_write_bytecode = True

ROOT = Path(__file__).parents[1]
sys.path[:0] = [str(ROOT / "runner"), str(ROOT / "lambdas" / "discord")]
