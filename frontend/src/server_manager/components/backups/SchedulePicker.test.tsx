import { useState } from "react";
import { describe, it, expect } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SchedulePicker } from "./SchedulePicker";
import {
  DEFAULT_VISUAL_SCHEDULE,
  buildCronExpression,
  describeCronExpression,
  formatCronPreview,
  isValidCronExpression,
  parseCronExpression,
} from "./backupUtils";

function Harness({ initialCron = "0 4 * * *" }: { initialCron?: string }) {
  const [cron, setCron] = useState(initialCron);
  return (
    <div>
      <SchedulePicker value={cron} onChange={setCron} />
      <output data-testid="cron-value">{cron}</output>
    </div>
  );
}

function currentCron(): string {
  return screen.getByTestId("cron-value").textContent ?? "";
}

describe("SchedulePicker", () => {
  it("defaults to a daily 04:00 schedule and updates the live preview", () => {
    render(<Harness />);

    expect(screen.getByRole("button", { name: "Daily" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByLabelText("Time of day")).toHaveValue("04:00");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every day at 04:00",
    );
    expect(screen.getByTestId("schedule-cron")).toHaveTextContent("0 4 * * *");
    expect(currentCron()).toBe("0 4 * * *");

    fireEvent.change(screen.getByLabelText("Time of day"), {
      target: { value: "06:15" },
    });

    expect(currentCron()).toBe("15 6 * * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every day at 06:15",
    );
    expect(screen.getByTestId("schedule-cron")).toHaveTextContent("15 6 * * *");
  });

  it("builds hourly cron expressions for interval and minute selections", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(screen.getByRole("button", { name: "Hourly" }));

    expect(currentCron()).toBe("0 * * * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every hour at :00",
    );

    fireEvent.change(screen.getByLabelText("Hourly interval"), {
      target: { value: "6" },
    });
    expect(currentCron()).toBe("0 */6 * * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every 6 hours at :00",
    );

    fireEvent.change(screen.getByLabelText("Hourly minute"), {
      target: { value: "15" },
    });
    expect(currentCron()).toBe("15 */6 * * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every 6 hours at :15",
    );

    fireEvent.change(screen.getByLabelText("Hourly interval"), {
      target: { value: "1" },
    });
    expect(currentCron()).toBe("15 * * * *");
  });

  it("builds weekly cron expressions for single and multi-day selections", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(screen.getByRole("button", { name: "Weekly" }));
    expect(currentCron()).toBe("0 4 * * sun");
    expect(screen.getByRole("button", { name: "Sun" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.change(screen.getByLabelText("Time of day"), {
      target: { value: "03:30" },
    });
    expect(currentCron()).toBe("30 3 * * sun");

    await user.click(screen.getByRole("button", { name: "Wed" }));
    expect(currentCron()).toBe("30 3 * * sun,wed");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every Sun, Wed at 03:30",
    );

    await user.click(screen.getByRole("button", { name: "Sun" }));
    expect(currentCron()).toBe("30 3 * * wed");
    expect(screen.getByRole("button", { name: "Sun" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByRole("button", { name: "Wed" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("builds monthly cron expressions with day-of-month and time", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(screen.getByRole("button", { name: "Monthly" }));
    expect(currentCron()).toBe("0 4 1 * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs on day 1 of every month at 04:00",
    );

    fireEvent.change(screen.getByLabelText("Day of month"), {
      target: { value: "15" },
    });
    expect(currentCron()).toBe("0 4 15 * *");

    fireEvent.change(screen.getByLabelText("Time of day"), {
      target: { value: "23:59" },
    });
    expect(currentCron()).toBe("59 23 15 * *");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs on day 15 of every month at 23:59",
    );
  });

  it("toggles to custom cron and validates 5-field expressions live", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(screen.getByRole("button", { name: "Custom cron" }));
    const input = screen.getByLabelText("Custom cron expression");
    expect(input).toHaveValue("0 4 * * *");

    fireEvent.change(input, { target: { value: "30 3 * * 0" } });
    expect(input).toHaveAttribute("aria-invalid", "false");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every Sun at 03:30",
    );

    fireEvent.change(input, { target: { value: "not a cron" } });
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Enter a valid 5-field cron expression.",
    );
    expect(currentCron()).toBe("not a cron");

    fireEvent.change(input, { target: { value: "0 */6 * * *" } });
    expect(input).toHaveAttribute("aria-invalid", "false");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every 6 hours at :00",
    );

    await user.click(screen.getByRole("button", { name: "Visual picker" }));
    expect(screen.getByRole("button", { name: "Hourly" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(currentCron()).toBe("0 */6 * * *");
  });

  it("hydrates visual mode from a standard cron expression", () => {
    render(<Harness initialCron="30 3 * * 0" />);

    expect(screen.getByRole("button", { name: "Weekly" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByLabelText("Time of day")).toHaveValue("03:30");
    expect(screen.getByRole("button", { name: "Sun" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Runs every Sun at 03:30",
    );
    expect(screen.getByTestId("schedule-cron")).toHaveTextContent("30 3 * * 0");
  });

  it("falls back to custom mode for non-standard expressions", () => {
    render(<Harness initialCron="0 3 * * 1-5" />);

    const input = screen.getByLabelText("Custom cron expression");
    expect(input).toHaveValue("0 3 * * 1-5");
    expect(input).toHaveAttribute("aria-invalid", "false");
    expect(screen.getByTestId("schedule-summary")).toHaveTextContent(
      "Valid custom cron schedule.",
    );
    expect(screen.queryByRole("button", { name: "Daily" })).not.toBeInTheDocument();
  });
});

describe("cron schedule helpers", () => {
  it("builds exact 5-field cron strings for every frequency", () => {
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "hourly",
        interval: 1,
        minute: 0,
      }),
    ).toBe("0 * * * *");
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "hourly",
        interval: 6,
        minute: 30,
      }),
    ).toBe("30 */6 * * *");
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "daily",
        hour: 4,
        minute: 0,
      }),
    ).toBe("0 4 * * *");
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "weekly",
        hour: 3,
        minute: 30,
        days: [0],
      }),
    ).toBe("30 3 * * sun");
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "weekly",
        hour: 3,
        minute: 30,
        days: [3, 0],
      }),
    ).toBe("30 3 * * sun,wed");
    expect(
      buildCronExpression({
        ...DEFAULT_VISUAL_SCHEDULE,
        frequency: "monthly",
        hour: 4,
        minute: 0,
        dayOfMonth: 15,
      }),
    ).toBe("0 4 15 * *");
  });

  it("parses standard expressions back into the visual model", () => {
    expect(parseCronExpression("0 * * * *")).toEqual(
      expect.objectContaining({ frequency: "hourly", interval: 1, minute: 0 }),
    );
    expect(parseCronExpression("0 */6 * * *")).toEqual(
      expect.objectContaining({ frequency: "hourly", interval: 6, minute: 0 }),
    );
    expect(parseCronExpression("0 4 * * *")).toEqual(
      expect.objectContaining({ frequency: "daily", hour: 4, minute: 0 }),
    );
    expect(parseCronExpression("30 3 * * 0")).toEqual(
      expect.objectContaining({ frequency: "weekly", days: [0], hour: 3, minute: 30 }),
    );
    expect(parseCronExpression("30 3 * * 0,3")).toEqual(
      expect.objectContaining({ frequency: "weekly", days: [0, 3] }),
    );
    expect(parseCronExpression("0 4 15 * *")).toEqual(
      expect.objectContaining({ frequency: "monthly", dayOfMonth: 15 }),
    );
    expect(parseCronExpression("0 4 31 * *")).toBeNull();
    expect(parseCronExpression("0 3 * * 1-5")).toBeNull();
    expect(parseCronExpression("bad")).toBeNull();
  });

  it("describes and previews expressions in plain English", () => {
    expect(describeCronExpression("0 4 * * *")).toBe("Every day at 04:00");
    expect(describeCronExpression("0 */6 * * *")).toBe("Every 6 hours at :00");
    expect(describeCronExpression("30 3 * * 0,3")).toBe(
      "Every Sun, Wed at 03:30",
    );
    expect(describeCronExpression("0 4 1 * *")).toBe(
      "On day 1 of every month at 04:00",
    );
    expect(formatCronPreview("0 4 * * *")).toBe("Runs every day at 04:00");
    expect(formatCronPreview("not a cron")).toBeNull();
    expect(isValidCronExpression("0 4 * * *")).toBe(true);
    expect(isValidCronExpression("0 3 * * 1-5")).toBe(true);
    expect(isValidCronExpression("0 3 * * 1-5/2")).toBe(true);
    expect(isValidCronExpression("0 4 * *")).toBe(false);
    expect(isValidCronExpression("0 24 * * *")).toBe(false);
    expect(isValidCronExpression("0 4 * * 8")).toBe(false);
  });
});
