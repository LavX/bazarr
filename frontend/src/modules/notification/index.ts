import { createElement, type ReactNode } from "react";
import type { NotificationData } from "@mantine/notifications";
import {
  faCircleCheck,
  faCircleInfo,
  faCircleXmark,
  faTriangleExclamation,
  type IconDefinition,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";

type NotificationLevel = "info" | "success" | "warning" | "error";

const LEVEL_META: Record<
  NotificationLevel,
  { icon: IconDefinition; color: string; token: string; label: string }
> = {
  info: {
    icon: faCircleInfo,
    color: "blue",
    token: "var(--bz-stat-queued)",
    label: "Info",
  },
  success: {
    icon: faCircleCheck,
    color: "green",
    token: "var(--bz-stat-completed)",
    label: "Success",
  },
  warning: {
    icon: faTriangleExclamation,
    color: "yellow",
    token: "var(--bz-stat-processing)",
    label: "Warning",
  },
  error: {
    icon: faCircleXmark,
    color: "red",
    token: "var(--bz-stat-failed)",
    label: "Error",
  },
};

export function notificationLevelFromColor(color: unknown): NotificationLevel {
  if (color === "success" || color === "green") return "success";
  if (color === "warning" || color === "yellow") return "warning";
  if (color === "error" || color === "red") return "error";
  return "info";
}

export function notificationColor(level: NotificationLevel): string {
  return LEVEL_META[level].color;
}

export function notificationIcon(level: NotificationLevel): ReactNode {
  const meta = LEVEL_META[level];
  return createElement(
    "span",
    {
      role: "img",
      "aria-label": meta.label,
      style: {
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        color: meta.token,
      },
    },
    createElement(FontAwesomeIcon, {
      icon: meta.icon,
      "aria-hidden": true,
    }),
  );
}

export const notification = {
  info: (title: string, message: string): NotificationData => ({
    title,
    message,
    color: LEVEL_META.info.color,
    icon: notificationIcon("info"),
    autoClose: 5 * 1000,
  }),

  success: (title: string, message: string): NotificationData => ({
    title,
    message,
    color: LEVEL_META.success.color,
    icon: notificationIcon("success"),
    autoClose: 5 * 1000,
  }),

  warn: (title: string, message: string): NotificationData => ({
    title,
    message,
    color: LEVEL_META.warning.color,
    icon: notificationIcon("warning"),
    autoClose: 6 * 1000,
  }),

  error: (title: string, message: string): NotificationData => ({
    title,
    message,
    color: LEVEL_META.error.color,
    icon: notificationIcon("error"),
    autoClose: 7 * 1000,
  }),
};
