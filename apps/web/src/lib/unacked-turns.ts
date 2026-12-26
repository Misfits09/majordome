/**
 * Turns sent on the socket that the server has not said it took. A connection can die between
 * the send and the delivery without the client knowing, so they are sent again on the next one:
 * the server runs a `message_id` once.
 */
export class UnackedTurns {
  private readonly frames = new Map<string, string>();

  remember(messageId: string | undefined, frame: string): void {
    if (messageId) this.frames.set(messageId, frame);
  }

  taken(messageId: string | undefined): void {
    if (messageId) this.frames.delete(messageId);
  }

  /** The person stopped the turn: nothing of it is to be started again. */
  clear(): void {
    this.frames.clear();
  }

  resend(socket: WebSocket): void {
    for (const frame of this.frames.values()) socket.send(frame);
  }
}
