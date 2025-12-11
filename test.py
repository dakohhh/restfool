from datetime import datetime
import yaml

data = {
    "app": "eatandvibe",
    "env": "production",
    "backend": {
        "base_url": "https://api.eatandvibe.codeforgex.dev/v1",
        "timeout": 30
    },
    "features": ["menu", "orders", "payments"],
    "limits": {"max_items": 100}
}

# create a friendly filename with readable datetime + unix timestamp
now = datetime.now()
readable = now.strftime("%Y-%m-%d_%H-%M-%S")
timestamp = int(now.timestamp())
filename = f"config_{readable}_{timestamp}.yaml"

# write YAML
with open(filename, "w", encoding="utf-8") as f:
    # safe_dump is recommended to avoid executing arbitrary tags
    yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)

print("Wrote YAML to", filename)