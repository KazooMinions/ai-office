"""Copy to config_local.py (git ignores it) and set your own paths."""
from pathlib import Path

VAULT_DIR = Path.home() / "Documents" / "My Vault" / "AI Office"   # office folder in your vault
WORKSPACE = Path.home() / "Documents"                              # where workers may read files
