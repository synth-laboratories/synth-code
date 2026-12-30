export const declaration = {
  "name": "board.question.created",
  "version": 1,
  "arguments": {
    "type": "object",
    "required": [
      "resource"
    ],
    "properties": {
      "resource": {
        "type": "string",
        "minLength": 1,
        "maxLength": 160
      }
    },
    "additionalProperties": false
  },
  "payload": {
    "type": "object",
    "required": [
      "region",
      "question"
    ],
    "properties": {
      "region": {
        "type": "string",
        "minLength": 1,
        "maxLength": 160
      },
      "question": {
        "type": "string",
        "minLength": 1,
        "maxLength": 2048
      }
    },
    "additionalProperties": false
  },
  "lifetime": "occurrence",
  "delivery": [
    "poll",
    "push"
  ],
  "audiences": [
    "external",
    "host",
    "local"
  ]
} as const;
export { project } from "./question.ts";
