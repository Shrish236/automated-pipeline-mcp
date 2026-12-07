// The free plan allows 50 outbound requests per invocation. Each run gets a budget below that, and
// work that does not fit is simply left for the next poll.

export class BudgetError extends Error {}

export class Budget {
  private used = 0;
  constructor(private readonly limit: number) {}

  take(): void {
    if (this.used >= this.limit) throw new BudgetError("outbound request budget used up");
    this.used += 1;
  }

  get remaining(): number {
    return this.limit - this.used;
  }
}
