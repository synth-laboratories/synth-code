def points(events):
    return [
        (e["seq"], e["payload"]["elapsed_ms"])
        for e in events
        if e["kind"] == "rollout.finished"
    ]
