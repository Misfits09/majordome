"use client";

import React, { useState } from "react";
import { Input, Textarea } from "./Field";

type Controlled = "value" | "onChange" | "type";

type ListProps = {
  value: string[];
  onChange: (value: string[]) => void;
  /** What ends an item; commas by default (items may hold spaces). */
  separator?: RegExp;
  lowercase?: boolean;
} & (
  | ({ multiline?: false } & Omit<React.InputHTMLAttributes<HTMLInputElement>, Controlled>)
  | ({ multiline: true } & Omit<React.TextareaHTMLAttributes<HTMLTextAreaElement>, Controlled>)
);

/**
 * A list typed as text. The text is kept as typed: writing back the parsed list at each key press
 * would swallow the separator before the next item. It gives way only when the list changes from
 * outside (another row took this place, a preset, a reload).
 */
export const ListInput: React.FC<ListProps> = (props) => {
  const { value, onChange, separator, lowercase, multiline, ...control } = props;
  const [between, joint] = multiline ? [separator ?? /\n/, "\n"] : [separator ?? /,/, ", "];
  const parse = (raw: string) =>
    (lowercase ? raw.toLowerCase() : raw)
      .split(between)
      .map((item) => item.trim())
      .filter(Boolean);
  const [typed, setTyped] = useState(() => value.join(joint));
  const parsed = parse(typed);
  const current = parsed.length === value.length && parsed.every((item, at) => item === value[at]);
  const text = current ? typed : value.join(joint);
  const change = (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
    setTyped(event.target.value);
    onChange(parse(event.target.value));
  };
  return multiline ? (
    <Textarea {...(control as React.TextareaHTMLAttributes<HTMLTextAreaElement>)} value={text} onChange={change} />
  ) : (
    <Input {...(control as React.InputHTMLAttributes<HTMLInputElement>)} value={text} onChange={change} />
  );
};
