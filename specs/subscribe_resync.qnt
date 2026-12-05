// One subscriber, a two-entry delivery window, and up to four committed facts.
// A snapshot response can cross later commits before the viewer installs it.
module subscribe_resync {
  type Stream = {
    head: int,
    commits: int -> int,
    projection: int -> int,
    cursor: int,
    rendered: int,
    mode: str,
    snapshotAt: int,
    snapshotProjection: int,
    recovered: bool,
    committedDuringResync: bool
  }

  var stream: Stream
  pure val window = 2
  pure val maxCommits = 4
  pure def extendDigest(digest: int, payload: int): int = 3 * digest + payload

  action init = stream' = {
    head: 0, commits: Map(), projection: Map(0 -> 0), cursor: 0, rendered: 0,
    mode: "live", snapshotAt: 0, snapshotProjection: 0, recovered: false,
    committedDuringResync: false
  }

  action publish(payload: int): bool = all {
    stream.head < maxCommits,
    val seq = stream.head + 1
    stream' = {
      ...stream,
      head: seq,
      commits: stream.commits.put(seq, payload),
      projection: stream.projection.put(seq, extendDigest(stream.projection.get(stream.head), payload)),
      committedDuringResync: stream.committedDuringResync or stream.mode == "snapshot"
    }
  }

  action receive = all {
    stream.mode == "live",
    stream.cursor < stream.head,
    stream.head - stream.cursor <= window,
    val seq = stream.cursor + 1
    stream' = {
      ...stream,
      cursor: seq,
      rendered: extendDigest(stream.rendered, stream.commits.get(seq))
    }
  }

  action lag = all {
    stream.mode == "live",
    stream.head - stream.cursor > window,
    stream' = { ...stream, mode: "lagged" }
  }

  action capture = all {
    stream.mode == "lagged",
    stream' = {
      ...stream,
      mode: "snapshot",
      snapshotAt: stream.head,
      snapshotProjection: stream.projection.get(stream.head)
    }
  }

  action install = all {
    stream.mode == "snapshot",
    stream' = {
      ...stream,
      mode: "live",
      cursor: stream.snapshotAt,
      rendered: stream.snapshotProjection,
      recovered: true
    }
  }

  action step = any {
    nondet payload = Set(1, 2).oneOf()
    publish(payload),
    receive,
    lag,
    capture,
    install,
    stream' = stream
  }

  val prefixMatches = stream.rendered == stream.projection.get(stream.cursor)
  val recoveredMatchesFresh =
    (stream.recovered and stream.cursor == stream.head) implies
      stream.rendered == stream.projection.get(stream.head)
  val resyncCrossesCommit =
    stream.recovered and stream.committedDuringResync and stream.cursor == stream.head
}
