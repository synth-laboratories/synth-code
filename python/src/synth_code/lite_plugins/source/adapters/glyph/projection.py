def rows(events):
    return [
        {"trial": e["object"], **e["payload"]}
        for e in events
        if e["kind"] == "rollout.finished"
    ]
