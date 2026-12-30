// The host validates the contract and checks the reader's grant before projection.
type Question = Readonly<{
  name: string;
  version: number;
  event: string;
  revision: number;
  data: Readonly<{ region: string; question: string }>;
}>;

export function project(message: Question): string {
  if (message.name !== "board.question.created" || message.version !== 1) {
    throw new Error("unsupported_contract");
  }
  return [message.event, message.revision, message.data.region, message.data.question].join(" · ");
}
