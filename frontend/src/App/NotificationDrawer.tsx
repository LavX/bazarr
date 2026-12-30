import { FunctionComponent, useEffect, useMemo, useState } from "react";
import { useInRouterContext, useNavigate } from "react-router";
import {
  ActionIcon,
  Anchor,
  Card,
  Collapse,
  Drawer,
  Group,
  Loader,
  Menu,
  RingProgress,
  Stack,
  Text,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import {
  faArrowUpRightFromSquare,
  faChevronDown,
  faChevronUp,
  faEllipsis,
  faPlay,
  faStop,
  faTowerBroadcast,
  faTurnDown,
  faTurnUp,
  faXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { usePermissions, useSystemJobs } from "@/apis/hooks";
import Jobs = System.Jobs;
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { startCase } from "lodash";
import { debounce } from "lodash";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import RelativeTime from "@/components/RelativeTime";
import { JobActions } from "@/modules/jobs";
import { progressPercent } from "@/utilities";
import { formatDurationSeconds } from "@/utilities/time";
import classes from "./NotificationDrawer.module.css";

const TERMINAL_DURATION_GROUPS = new Set(["completed", "stopped", "failed"]);

export function formatJobDuration(seconds: number | null | undefined): string {
  return formatDurationSeconds(seconds);
}

interface NotificationDrawerProps {
  opened: boolean;
  onClose: () => void;
}

const RouterJobLink: FunctionComponent<{
  link: System.JobLink;
  onNavigate: () => void;
}> = ({ link, onNavigate }) => {
  const navigate = useNavigate();
  return (
    <Anchor
      component="button"
      type="button"
      size="xs"
      style={{ alignSelf: "flex-start" }}
      onClick={() => {
        void navigate(link.path);
        onNavigate();
      }}
    >
      <Group gap={6} wrap="nowrap" display="inline-flex">
        <span>{link.label}</span>
        <FontAwesomeIcon icon={faArrowUpRightFromSquare} size="xs" />
      </Group>
    </Anchor>
  );
};

const JobLink: FunctionComponent<{
  link: System.JobLink;
  onNavigate: () => void;
}> = ({ link, onNavigate }) => {
  const inRouter = useInRouterContext();
  if (inRouter) {
    return <RouterJobLink link={link} onNavigate={onNavigate} />;
  }
  return (
    <Anchor
      href={link.path}
      size="xs"
      style={{ alignSelf: "flex-start" }}
      onClick={onNavigate}
    >
      <Group gap={6} wrap="nowrap" display="inline-flex">
        <span>{link.label}</span>
        <FontAwesomeIcon icon={faArrowUpRightFromSquare} size="xs" />
      </Group>
    </Anchor>
  );
};

// A job the user stopped never finished, so it must not wear the completed
// ring; its card still shows the queue's "Cancelled by user" line. A progress
// job keeps the partial ring it had already earned. Stopped rows arrive as
// cancelled, or as completed with the flag, and both group as "stopped".
function jobShowsRing(job: Jobs | undefined, status: string) {
  if (status === "pending") {
    return false;
  }
  if (job?.is_progress) {
    return true;
  }
  return status === "failed" || (status === "completed" && !job?.stopped);
}

const NotificationDrawer: FunctionComponent<NotificationDrawerProps> = ({
  opened,
  onClose,
}) => {
  const [openMenus, setOpenMenus] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!opened) {
      setOpenMenus({});
    }
  }, [opened]);

  const handleMenuAction = (
    jobId: number,
    action: () => void,
    menuKey: string,
  ) => {
    setOpenMenus((prev) => ({ ...prev, [menuKey]: false }));
    setTimeout(() => action(), 50);
  };

  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const {
    data: jobs,
    isLoading: jobsLoading,
    error: jobsError,
  } = useSystemJobs();
  const client = useQueryClient();
  const { mutate: deleteJob, isPending: isCancelling } = useMutation({
    mutationKey: [QueryKeys.System, QueryKeys.Jobs, "delete"],
    mutationFn: (id: number) => api.system.deleteJobs(id),
    onSuccess: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
  });

  const { mutate: clearQueue } = useMutation({
    mutationKey: [QueryKeys.System, QueryKeys.Jobs, "clear"],
    mutationFn: (queueName: string) => api.system.clearJobs(queueName),
    onSuccess: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
  });

  const { mutate: actionOnJobs } = useMutation({
    mutationKey: [QueryKeys.System, QueryKeys.Jobs, "action"],
    mutationFn: (param: { id: number; action: string }) =>
      api.system.actionOnJobs(param.id, param.action),
    onSuccess: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
  });

  const debouncedActionOnJobs = useMemo(
    () => debounce(actionOnJobs, 300),
    [actionOnJobs],
  );

  const debouncedDeleteJob = useMemo(
    () => debounce(deleteJob, 300),
    [deleteJob],
  );

  const [collapsedSections, setCollapsedSections] = useState<
    Record<string, boolean>
  >({
    running: false,
    pending: false,
    completed: false,
  });

  const toggleSection = (section: string) => {
    setCollapsedSections((prev) => ({
      ...prev,
      [section]: !prev[section],
    }));
  };

  return (
    <Drawer
      opened={opened}
      onClose={onClose}
      title="Jobs Manager"
      position="right"
      size="lg"
      overlayProps={{ opacity: 0.35, blur: 2 }}
    >
      {jobsLoading && (
        <Group justify="center" p="md">
          <Loader size="sm" />
          <Text size="sm">Loading jobs…</Text>
        </Group>
      )}

      {!jobsLoading && jobsError && (
        <Card withBorder padding="md" radius="md">
          <Text c="red.6" size="sm">
            Failed to load jobs.
          </Text>
        </Card>
      )}

      {!jobsLoading &&
        !jobsError &&
        (Array.isArray(jobs) ? (
          <>
            {jobs.length > 0 ? (
              (() => {
                const grouped = Object.groupBy(jobs as Jobs[], (job): string =>
                  // A stopped job ends as cancelled, and a row recorded
                  // while a stop still read as completed carries the flag,
                  // so both never finished and get a group of their own.
                  job?.status === "cancelled" ||
                  (job?.status === "completed" && job?.stopped)
                    ? "stopped"
                    : (job?.status ?? "unknown"),
                );

                const order: string[] = [
                  "running",
                  "pending",
                  "failed",
                  "stopped",
                  "completed",
                  "unknown",
                ];

                return order
                  .filter((status) => (grouped[status]?.length ?? 0) > 0)
                  .map((status) => {
                    const groupJobs = grouped[status] ?? [];
                    return (
                      <Stack key={status} mt="md">
                        <Group justify="space-between" wrap="nowrap">
                          <Group gap="xs">
                            <Title order={3}>
                              <UnstyledButton
                                type="button"
                                aria-expanded={!collapsedSections[status]}
                                aria-label={`${collapsedSections[status] ? "Expand" : "Collapse"} ${startCase(status)} jobs`}
                                onClick={() => toggleSection(status)}
                                style={{
                                  display: "inline-flex",
                                  alignItems: "center",
                                  gap: 8,
                                  font: "inherit",
                                  color: "inherit",
                                }}
                              >
                                <FontAwesomeIcon
                                  icon={
                                    collapsedSections[status]
                                      ? faChevronDown
                                      : faChevronUp
                                  }
                                  size="sm"
                                  style={{ opacity: 0.5 }}
                                />
                                <span>{startCase(status)}</span>
                              </UnstyledButton>
                            </Title>
                            {status !== "running" && canWrite && (
                              <Menu
                                position="bottom-end"
                                withArrow
                                opened={openMenus[`queue-${status}`] || false}
                                onChange={(opened) =>
                                  setOpenMenus((prev) => ({
                                    ...prev,
                                    [`queue-${status}`]: opened,
                                  }))
                                }
                              >
                                <Menu.Target>
                                  <ActionIcon
                                    variant="subtle"
                                    color="gray"
                                    size="sm"
                                    aria-label={`${startCase(status)} queue actions`}
                                  >
                                    <FontAwesomeIcon icon={faEllipsis} />
                                  </ActionIcon>
                                </Menu.Target>
                                <Menu.Dropdown>
                                  <Menu.Item
                                    color="red"
                                    leftSection={
                                      <FontAwesomeIcon icon={faXmark} />
                                    }
                                    onClick={
                                      // Stopped jobs are recorded in the
                                      // completed queue, so that is the queue
                                      // their group clears.
                                      () =>
                                        handleMenuAction(
                                          0,
                                          () =>
                                            clearQueue(
                                              status === "stopped"
                                                ? "completed"
                                                : status,
                                            ),
                                          `queue-${status}`,
                                        )
                                    }
                                  >
                                    Clear this queue
                                  </Menu.Item>
                                </Menu.Dropdown>
                              </Menu>
                            )}
                          </Group>
                          <Text size="xs" c="var(--bz-text-tertiary)">
                            {groupJobs.length} job
                            {groupJobs.length > 1 ? "s" : ""}
                          </Text>
                        </Group>

                        <Collapse expanded={!collapsedSections[status]}>
                          <Stack>
                            {groupJobs
                              .toSorted((a, b) => {
                                if (status === "pending") {
                                  return 0; // Keep original order for pending jobs
                                }
                                // Sort by last_run_time descending (newest first)
                                const aTime = a?.last_run_time
                                  ? new Date(a.last_run_time).getTime()
                                  : 0;
                                const bTime = b?.last_run_time
                                  ? new Date(b.last_run_time).getTime()
                                  : 0;
                                return bTime - aTime;
                              })
                              .map((job) => {
                                const formattedDuration =
                                  TERMINAL_DURATION_GROUPS.has(status)
                                    ? formatJobDuration(job?.duration)
                                    : "";
                                return (
                                  <Card
                                    key={`job-${job?.job_id}-${job?.status}`}
                                    withBorder
                                    radius="lg"
                                    padding="xs"
                                  >
                                    <Group
                                      gap="xs"
                                      align="flex-start"
                                      wrap="nowrap"
                                    >
                                      {jobShowsRing(job, status) && (
                                        <Tooltip
                                          label={`${job.progress_value}/${job.progress_max}`}
                                          position="right"
                                        >
                                          <div
                                            role="progressbar"
                                            aria-label={`${job?.job_name ?? "Job"} progress`}
                                            aria-valuemin={0}
                                            aria-valuemax={100}
                                            aria-valuenow={
                                              status === "completed" &&
                                              job.progress_max == 0 &&
                                              job.progress_value == 0
                                                ? 100
                                                : Math.round(
                                                    progressPercent(
                                                      job.progress_value,
                                                      job.progress_max,
                                                    ),
                                                  )
                                            }
                                          >
                                            <RingProgress
                                              size={
                                                status === "running" ? 76 : 58
                                              }
                                              thickness={
                                                status === "running" ? 6 : 4
                                              }
                                              sections={[
                                                {
                                                  value:
                                                    status === "completed" &&
                                                    job.progress_max == 0 &&
                                                    job.progress_value == 0
                                                      ? 100
                                                      : progressPercent(
                                                          job.progress_value,
                                                          job.progress_max,
                                                        ),
                                                  color:
                                                    status === "completed"
                                                      ? "green"
                                                      : status === "failed"
                                                        ? "red"
                                                        : "brand",
                                                },
                                              ]}
                                              label={
                                                <Text
                                                  ta="center"
                                                  size={
                                                    status === "running"
                                                      ? "sm"
                                                      : "xs"
                                                  }
                                                  fw={700}
                                                  c={
                                                    status === "completed"
                                                      ? "green"
                                                      : status === "failed"
                                                        ? "red"
                                                        : undefined
                                                  }
                                                >
                                                  {status === "completed" &&
                                                  job.progress_max == 0 &&
                                                  job.progress_value == 0
                                                    ? 100
                                                    : Math.round(
                                                        progressPercent(
                                                          job.progress_value,
                                                          job.progress_max,
                                                        ),
                                                      )}
                                                  %
                                                </Text>
                                              }
                                              className={
                                                status === "running"
                                                  ? classes.pulse
                                                  : undefined
                                              }
                                            />
                                          </div>
                                        </Tooltip>
                                      )}
                                      <Stack
                                        gap={4}
                                        style={{ flex: 1, minWidth: 0 }}
                                      >
                                        <Group
                                          justify="space-between"
                                          align="flex-start"
                                          gap="xs"
                                          wrap="nowrap"
                                        >
                                          <Tooltip
                                            label={`Job ID: ${job?.job_id}`}
                                          >
                                            <Text fw={500} size="sm">
                                              {job?.job_name}
                                            </Text>
                                          </Tooltip>
                                          {job?.is_signalr && (
                                            <Tooltip
                                              label={"Live event initiated"}
                                            >
                                              <FontAwesomeIcon
                                                icon={faTowerBroadcast}
                                              />
                                            </Tooltip>
                                          )}
                                          <Group
                                            gap={4}
                                            style={{ flexShrink: 0 }}
                                          >
                                            {status === "running" ? (
                                              <Group gap={4} wrap="nowrap">
                                                <RelativeTime
                                                  key={`job-timestamp-${job?.job_id}`}
                                                  date={
                                                    job?.last_run_time ||
                                                    new Date()
                                                  }
                                                  minPeriod={5}
                                                />
                                                {canWrite && (
                                                  <Tooltip label="Stop job">
                                                    <ActionIcon
                                                      variant="subtle"
                                                      color="red"
                                                      size="sm"
                                                      aria-label={`Stop ${job?.job_name ?? "job"}`}
                                                      onClick={() =>
                                                        job?.job_id &&
                                                        debouncedActionOnJobs({
                                                          id: job.job_id,
                                                          action: "cancel",
                                                        })
                                                      }
                                                    >
                                                      <FontAwesomeIcon
                                                        icon={faStop}
                                                        size="xs"
                                                      />
                                                    </ActionIcon>
                                                  </Tooltip>
                                                )}
                                              </Group>
                                            ) : status === "pending" &&
                                              canWrite ? (
                                              <Menu
                                                position="bottom-end"
                                                withArrow
                                                opened={
                                                  openMenus[
                                                    `job-${job?.job_id}`
                                                  ] || false
                                                }
                                                onChange={(opened) =>
                                                  setOpenMenus((prev) => ({
                                                    ...prev,
                                                    [`job-${job?.job_id}`]:
                                                      opened,
                                                  }))
                                                }
                                              >
                                                <Menu.Target>
                                                  <ActionIcon
                                                    variant="subtle"
                                                    color="gray"
                                                    size="sm"
                                                    aria-label={`Actions for ${job?.job_name ?? "job"}`}
                                                  >
                                                    <FontAwesomeIcon
                                                      icon={faEllipsis}
                                                    />
                                                  </ActionIcon>
                                                </Menu.Target>
                                                <Menu.Dropdown>
                                                  <Menu.Item
                                                    leftSection={
                                                      <FontAwesomeIcon
                                                        icon={faTurnUp}
                                                      />
                                                    }
                                                    onClick={() =>
                                                      handleMenuAction(
                                                        job?.job_id || 0,
                                                        () =>
                                                          job?.job_id &&
                                                          debouncedActionOnJobs(
                                                            {
                                                              id: job.job_id,
                                                              action:
                                                                "move_top",
                                                            },
                                                          ),
                                                        `job-${job?.job_id}`,
                                                      )
                                                    }
                                                  >
                                                    Move to top
                                                  </Menu.Item>
                                                  <Menu.Item
                                                    leftSection={
                                                      <FontAwesomeIcon
                                                        icon={faTurnDown}
                                                      />
                                                    }
                                                    onClick={() =>
                                                      handleMenuAction(
                                                        job?.job_id || 0,
                                                        () =>
                                                          job?.job_id &&
                                                          debouncedActionOnJobs(
                                                            {
                                                              id: job.job_id,
                                                              action:
                                                                "move_bottom",
                                                            },
                                                          ),
                                                        `job-${job?.job_id}`,
                                                      )
                                                    }
                                                  >
                                                    Move to bottom
                                                  </Menu.Item>
                                                  <Menu.Divider />
                                                  <Menu.Item
                                                    leftSection={
                                                      <FontAwesomeIcon
                                                        icon={faPlay}
                                                      />
                                                    }
                                                    onClick={() =>
                                                      handleMenuAction(
                                                        job?.job_id || 0,
                                                        () =>
                                                          job?.job_id &&
                                                          debouncedActionOnJobs(
                                                            {
                                                              id: job.job_id,
                                                              action:
                                                                "force_start",
                                                            },
                                                          ),
                                                        `job-${job?.job_id}`,
                                                      )
                                                    }
                                                  >
                                                    Force Start
                                                  </Menu.Item>
                                                  <Menu.Divider />
                                                  <Menu.Item
                                                    color="red"
                                                    leftSection={
                                                      <FontAwesomeIcon
                                                        icon={faXmark}
                                                      />
                                                    }
                                                    onClick={() =>
                                                      handleMenuAction(
                                                        job?.job_id || 0,
                                                        () =>
                                                          job?.job_id &&
                                                          debouncedDeleteJob(
                                                            job.job_id,
                                                          ),
                                                        `job-${job?.job_id}`,
                                                      )
                                                    }
                                                    disabled={isCancelling}
                                                  >
                                                    Cancel
                                                  </Menu.Item>
                                                </Menu.Dropdown>
                                              </Menu>
                                            ) : (
                                              <Stack gap={2} align="flex-end">
                                                <RelativeTime
                                                  key={`job-timestamp-${job?.job_id}`}
                                                  date={
                                                    job?.last_run_time ||
                                                    new Date()
                                                  }
                                                  minPeriod={5}
                                                />
                                                {formattedDuration && (
                                                  <Text
                                                    size="xs"
                                                    c="var(--bz-text-tertiary)"
                                                  >
                                                    Duration:{" "}
                                                    {formattedDuration}
                                                  </Text>
                                                )}
                                              </Stack>
                                            )}
                                          </Group>
                                        </Group>
                                        {job?.progress_message &&
                                          job.progress_message !==
                                            job.error?.message && (
                                            <Text
                                              size="xs"
                                              c="var(--bz-text-tertiary)"
                                            >
                                              {job.progress_message}
                                            </Text>
                                          )}
                                        {status === "failed" &&
                                          job?.error?.message && (
                                            <Text size="xs" c="red.6">
                                              {job.error.message}
                                            </Text>
                                          )}
                                        {job?.link?.path &&
                                          job?.link?.label && (
                                            <JobLink
                                              link={job.link}
                                              onNavigate={onClose}
                                            />
                                          )}
                                        {job && <JobActions job={job} />}
                                      </Stack>
                                    </Group>
                                  </Card>
                                );
                              })}
                          </Stack>
                        </Collapse>
                      </Stack>
                    );
                  });
              })()
            ) : (
              <Text c="var(--bz-text-tertiary)" ta="center" py="xl">
                No jobs to display
              </Text>
            )}
          </>
        ) : (
          <Card withBorder padding="md" radius="md">
            <Text size="sm" c="var(--bz-text-tertiary)" mb="xs">
              Jobs
            </Text>
            <Text
              size="xs"
              style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}
            >
              {typeof jobs === "string" ? jobs : JSON.stringify(jobs, null, 2)}
            </Text>
          </Card>
        ))}
    </Drawer>
  );
};

export default NotificationDrawer;
