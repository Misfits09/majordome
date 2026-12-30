"use client";

import React, { useId, useState } from "react";
import { HelpCircle, Send } from "lucide-react";
import { DecisionQuestion } from "../types/mission";
import { useAuth } from "./AuthProvider";
import { Button } from "./ui/Button";
import { isComposing } from "../lib/composing";

interface DecisionCardProps {
  decision: DecisionQuestion;
  onSubmit: (selectedOptions: string[], customText?: string) => void;
}

/** A question the agent asks: one choice (radios) or several (checkboxes), and a free answer.
 * Number keys pick an option only while focus is inside the card, never from the composer. */
export const DecisionCard: React.FC<DecisionCardProps> = ({ decision, onSubmit }) => {
  const multi = decision.is_multi_select;
  const viewer = useAuth().user?.user_id;
  const notTheirs = decision.answerer_user_id !== undefined && decision.answerer_user_id !== viewer;
  const recommended = decision.default_recommended_option || "";
  // Only a recommendation is chosen in advance, and only until the person says something else.
  const [selected, setSelected] = useState<string[]>(recommended ? [recommended] : []);
  const [chosenByHand, setChosenByHand] = useState(false);
  const [other, setOther] = useState("");
  const groupName = useId();
  const otherId = useId();

  const toggle = (option: string) => {
    setChosenByHand(true);
    setSelected((current) =>
      multi ? (current.includes(option) ? current.filter((o) => o !== option) : [...current, option]) : [option]
    );
  };

  const write = (text: string) => {
    setOther(text);
    if (text.trim() && !chosenByHand) setSelected([]);
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLFormElement>) => {
    if (isComposing(event)) return;
    if (event.target instanceof HTMLInputElement && event.target.type === "text") return;
    const index = Number.parseInt(event.key, 10);
    if (index >= 1 && index <= decision.options.length) {
      event.preventDefault();
      toggle(decision.options[index - 1]);
    }
  };

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    if (notTheirs || (selected.length === 0 && !other.trim())) return;
    onSubmit(selected, other.trim() || undefined);
  };

  return (
    <div
      data-testid="decision-card"
      role="group"
      aria-label="The agent asks a question"
      className="rounded-xl border border-cyan/50 bg-surface-card p-4 text-sm shadow-sm"
    >
      <div className="mb-2 flex items-center gap-2 text-cyan-800 dark:text-cyan">
        <HelpCircle className="h-4 w-4" aria-hidden="true" />
        <span className="text-xs font-semibold">
          {decision.subagent_role
            ? `The ${decision.subagent_role.replace(/_/g, " ")} subagent asks`
            : "The agent asks"}
        </span>
      </div>
      <form onSubmit={handleSubmit} onKeyDown={onKeyDown} className="space-y-3">
        <fieldset className="space-y-2">
          <legend className="mb-2 text-base font-medium text-foreground">{decision.question_text}</legend>
          {decision.options.map((option, idx) => {
            const checked = selected.includes(option);
            return (
              <label
                key={option}
                className={`flex cursor-pointer items-center gap-3 rounded-md border p-3 transition-colors ${
                  checked ? "border-cyan bg-cyan/10" : "border-border hover:bg-surface-elevated"
                }`}
              >
                <input
                  type={multi ? "checkbox" : "radio"}
                  name={groupName}
                  value={option}
                  checked={checked}
                  onChange={() => toggle(option)}
                  data-testid={`decision-option-${idx + 1}`}
                />
                <span className="font-mono text-xs text-neutral-600 dark:text-neutral-400" aria-hidden="true">
                  {idx + 1}
                </span>
                <span className="text-foreground">{option}</span>
                {option === recommended && (
                  <span className="rounded border border-cyan/40 px-1.5 py-0.5 text-[11px] text-cyan-800 dark:text-cyan">
                    Recommended
                  </span>
                )}
              </label>
            );
          })}
        </fieldset>
        <div className="space-y-1">
          <label htmlFor={otherId} className="text-xs font-medium text-neutral-700 dark:text-neutral-300">
            {decision.options.length > 0 ? "Other (or more details)" : "Your answer"}
          </label>
          <input
            id={otherId}
            type="text"
            data-testid="decision-other"
            value={other}
            onChange={(e) => write(e.target.value)}
            className="w-full rounded border border-border bg-surface-base px-3 py-2 text-sm text-foreground focus:border-cyan focus:outline-none"
          />
          {!multi && selected.length > 0 && other.trim() && (
            <p className="flex flex-wrap items-center gap-x-2 text-xs text-foreground" data-testid="decision-both">
              Sent with your choice, “{selected[0]}”.
              <button type="button" onClick={() => setSelected([])} className="cursor-pointer underline">
                Answer with this text only
              </button>
            </p>
          )}
        </div>
        {notTheirs && (
          <p className="text-xs text-foreground" data-testid="decision-not-yours">
            This work runs on another member&apos;s own runner or subscription, so only they can answer. What you
            write in the composer waits for a turn of its own.
          </p>
        )}
        <div className="flex justify-end">
          <Button
            type="submit"
            variant="primary"
            disabled={notTheirs || (selected.length === 0 && !other.trim())}
            data-testid="decision-submit"
          >
            <Send className="h-3.5 w-3.5" aria-hidden="true" />
            Answer
          </Button>
        </div>
      </form>
    </div>
  );
};
