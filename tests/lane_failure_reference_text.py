"""Read and write the diffable, factored lane-failure reference."""
import copy
import hashlib
import json


LANE_REFERENCE_FILE = "lane_failure_suite_observations.jsonl"


def write_lane_failure_reference(path, data):
    pools = {name: [] for name in ("branches", "functions")}
    indexes = {name: {} for name in pools}

    def intern_lane_reference_value(pool, value):
        key = json.dumps(value, sort_keys=True, separators=(",", ":"))
        if key not in indexes[pool]:
            indexes[pool][key] = len(pools[pool])
            pools[pool].append(value)
        return indexes[pool][key]

    cell_names = list(data["header"]["dimensions"])
    observations = {}
    rows = []
    for row in data["rows"]:
        observation_json = json.dumps(row["observed"], sort_keys=True, separators=(",", ":"))
        observation_key = hashlib.sha256(observation_json.encode()).hexdigest()
        if observation_key in observations and observations[observation_key] != row["observed"]:
            raise ValueError("Observation digest collision")
        observations[observation_key] = row["observed"]
        encoded = [
            [data["header"]["dimensions"][name].index(row["cell"][name]) for name in cell_names],
            observation_key,
            [intern_lane_reference_value("branches", value) for value in row["branches"]],
            [intern_lane_reference_value("functions", value) for value in row["executed_functions"]],
        ]
        if "labels" in row:
            encoded.append(row["labels"])
        rows.append(encoded)
    metadata = {key: value for key, value in data.items() if key != "rows"}
    metadata.update({"cell_names": cell_names, "pools": pools})
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        for key, value in sorted(observations.items()):
            stream.write(json.dumps({"observation": key, "value": value}, sort_keys=True, separators=(",", ":")) + "\n")
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n")


def read_lane_failure_reference(path):
    with path.open(encoding="utf-8") as stream:
        metadata = json.loads(next(stream))
        pools = metadata.pop("pools")
        names = metadata.pop("cell_names")
        rows = []
        observations = {}
        for line in stream:
            encoded = json.loads(line)
            if isinstance(encoded, dict):
                observations[encoded["observation"]] = encoded["value"]
                continue
            row = {
                "cell": {name: metadata["header"]["dimensions"][name][index] for name, index in zip(names, encoded[0], strict=True)},
                "observed": copy.deepcopy(observations[encoded[1]]),
                "branches": [copy.deepcopy(pools["branches"][index]) for index in encoded[2]],
                "executed_functions": [copy.deepcopy(pools["functions"][index]) for index in encoded[3]],
            }
            if len(encoded) == 5:
                row["labels"] = encoded[4]
            rows.append(row)
    return {**metadata, "rows": rows}
