-- The host passes a previously validated record. The projection has no host capabilities.
return function(message)
    assert(message.name == "board.question.created" and message.version == 1, "unsupported_contract")
    return table.concat({
        message.event,
        tostring(message.revision),
        message.data.region,
        message.data.question,
    }, " · ")
end
