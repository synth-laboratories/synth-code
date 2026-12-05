// One pending steer can return to a shared queue when the source turn ends.
// Two other agents can see the queue entry before either claims it, while an
// adapter reply for the source turn can arrive before or after the handoff.
module turn_handoff {
  type Handoff = {
    turn: int, running: bool, owner: int, input: str, requestTurn: int,
    deliveredTurn: int, deliveredOwner: int, deliveries: int, completed: Set[int],
    observedQueue: Set[int], staleReply: bool, staleClaim: bool
  }

  var handoff: Handoff

  action init = handoff' = {
    turn: 1, running: true, owner: 1, input: "idle", requestTurn: 0,
    deliveredTurn: 0, deliveredOwner: 0, deliveries: 0, completed: Set(),
    observedQueue: Set(), staleReply: false, staleClaim: false
  }

  action steer = all {
    handoff.running and handoff.turn == 1,
    handoff.input == "idle",
    handoff' = { ...handoff, input: "pending", requestTurn: handoff.turn }
  }

  action reply = all {
    handoff.requestTurn != 0,
    if (handoff.running and handoff.turn == handoff.requestTurn and handoff.input == "pending")
      handoff' = {
        ...handoff, input: "steered", deliveredTurn: handoff.requestTurn,
        deliveredOwner: handoff.owner, deliveries: handoff.deliveries + 1
      }
    else handoff' = { ...handoff, staleReply: true }
  }

  action finish = all {
    handoff.running,
    handoff' = {
      ...handoff,
      running: false,
      completed: handoff.completed.union(Set(handoff.turn)),
      input: if (handoff.input == "pending") "queued" else handoff.input
    }
  }

  action observeQueue(agent: int): bool = all {
    handoff.input == "queued",
    not(handoff.observedQueue.contains(agent)),
    handoff' = { ...handoff, observedQueue: handoff.observedQueue.union(Set(agent)) }
  }

  action claim(agent: int): bool = all {
    handoff.observedQueue.contains(agent),
    val remaining = handoff.observedQueue.exclude(Set(agent))
    if (handoff.input == "queued")
      handoff' = {
        ...handoff, turn: 2, running: true, owner: agent, input: "admitted",
        deliveredTurn: 2, deliveredOwner: agent, deliveries: handoff.deliveries + 1,
        observedQueue: remaining
      }
    else handoff' = { ...handoff, observedQueue: remaining, staleClaim: true }
  }

  action step = any {
    steer,
    reply,
    finish,
    nondet agent = Set(2, 3).oneOf()
    observeQueue(agent),
    nondet agent = Set(2, 3).oneOf()
    claim(agent),
    handoff' = handoff
  }

  val atMostOnce = handoff.deliveries <= 1
  val noStrandedSteer = handoff.input == "pending" implies
    (handoff.running and handoff.requestTurn == handoff.turn)
  val deliveryAuthority = all {
    (handoff.input == "steered") implies
      (handoff.deliveredTurn == handoff.requestTurn and handoff.deliveredOwner == 1),
    (handoff.input == "admitted") implies
      (handoff.deliveredTurn > handoff.requestTurn and handoff.completed.contains(handoff.requestTurn)
        and handoff.deliveredOwner != 1 and handoff.deliveredOwner == handoff.owner)
  }
  val lateReplyAfterHandoff = handoff.input == "admitted" and handoff.staleReply
  val contendersRace = handoff.input == "admitted" and handoff.staleClaim
}
