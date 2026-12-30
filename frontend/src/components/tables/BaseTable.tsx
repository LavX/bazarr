import React, { ReactNode, useMemo, useState } from "react";
import { Box, Skeleton, Table, Text, UnstyledButton } from "@mantine/core";
import {
  flexRender,
  Header,
  Row,
  Table as TableInstance,
} from "@tanstack/react-table";
import clsx from "clsx";
import { useIsLoading } from "@/contexts";
import { usePageSize } from "@/utilities/storage";
import styles from "@/components/tables/BaseTable.module.scss";

export type BaseTableProps<T extends object> = {
  instance: TableInstance<T>;
  tableStyles?: TableStyleProps<T>;
  className?: string;
};

export interface TableStyleProps<T extends object> {
  ariaLabel?: string;
  emptyText?: string;
  striped?: boolean;
  placeholder?: number;
  hideHeader?: boolean;
  fixHeader?: boolean;
  headersRenderer?: (headers: Header<T, unknown>[]) => React.JSX.Element[];
  rowRenderer?: (row: Row<T>) => Nullable<React.JSX.Element>;
}

function sortAnnouncementLabel<T extends object>(
  header: Header<T, unknown>,
  nextDir: "asc" | "desc" | false,
): string {
  const columnLabel =
    typeof header.column.columnDef.header === "string" &&
    header.column.columnDef.header.trim()
      ? header.column.columnDef.header.trim()
      : header.column.id;
  if (nextDir === "asc") return `Sorted by ${columnLabel}, ascending`;
  if (nextDir === "desc") return `Sorted by ${columnLabel}, descending`;
  return `Cleared sorting on ${columnLabel}`;
}

function renderDefaultHeaders<T extends object>(
  headers: Header<T, unknown>[],
  tableSupportsSorting: boolean,
  onSortAnnounce: (message: string) => void,
): React.JSX.Element[] {
  return headers.map((header) => {
    const canSort = tableSupportsSorting && header.column.getCanSort();
    const sorted = header.column.getIsSorted();
    const ariaSort = canSort
      ? sorted === "asc"
        ? "ascending"
        : sorted === "desc"
          ? "descending"
          : "none"
      : undefined;

    const content = flexRender(
      header.column.columnDef.header,
      header.getContext(),
    );

    return (
      <Table.Th
        scope="col"
        aria-sort={ariaSort}
        className={header.column.columnDef.meta?.className}
        style={{ whiteSpace: "nowrap" }}
        key={header.id}
      >
        {canSort && content ? (
          <UnstyledButton
            type="button"
            className={styles.sortButton}
            onClick={(event) => {
              const nextDir = header.column.getNextSortingOrder();
              header.column.getToggleSortingHandler()?.(event);
              onSortAnnounce(sortAnnouncementLabel(header, nextDir));
            }}
          >
            <span>{content}</span>
            {sorted && (
              <span aria-hidden="true">
                {sorted === "asc" ? "\u25B2" : "\u25BC"}
              </span>
            )}
          </UnstyledButton>
        ) : (
          content
        )}
      </Table.Th>
    );
  });
}

function DefaultRowRenderer<T extends object>(
  row: Row<T>,
): React.JSX.Element | null {
  return (
    <Table.Tr key={row.id}>
      {row.getVisibleCells().map((cell) => (
        <Table.Td
          className={cell.column.columnDef.meta?.className}
          key={cell.id}
        >
          {flexRender(cell.column.columnDef.cell, cell.getContext())}
        </Table.Td>
      ))}
    </Table.Tr>
  );
}

export default function BaseTable<T extends object>(props: BaseTableProps<T>) {
  const { instance, tableStyles, className } = props;
  const [sortStatus, setSortStatus] = useState("");

  const customHeadersRenderer = tableStyles?.headersRenderer;
  const rowRenderer = tableStyles?.rowRenderer ?? DefaultRowRenderer;

  const colCount = useMemo(() => {
    return instance
      .getHeaderGroups()
      .reduce(
        (prev, curr) =>
          curr.headers.length > prev ? curr.headers.length : prev,
        0,
      );
  }, [instance]);

  const empty = instance.getRowCount() === 0;

  const pageSize = usePageSize();
  const isLoading = useIsLoading();

  let body: ReactNode;

  if (isLoading) {
    body = Array(tableStyles?.placeholder ?? pageSize)
      .fill(0)
      .map((_, i) => (
        <Table.Tr key={i}>
          <Table.Td colSpan={colCount}>
            <Skeleton height={24}></Skeleton>
          </Table.Td>
        </Table.Tr>
      ));
  } else if (empty && tableStyles?.emptyText) {
    body = (
      <Table.Tr>
        <Table.Td colSpan={colCount}>
          <Text ta="center">{tableStyles.emptyText}</Text>
        </Table.Td>
      </Table.Tr>
    );
  } else {
    body = instance.getRowModel().rows.map((row) => {
      return rowRenderer(row);
    });
  }

  const tableSupportsSorting = Boolean(
    instance.options.getSortedRowModel || instance.options.manualSorting,
  );

  return (
    <Box
      className={styles.container}
      role="region"
      aria-label={tableStyles?.ariaLabel ?? "Data table"}
      tabIndex={0}
    >
      {tableSupportsSorting && (
        <span
          role={sortStatus ? "status" : undefined}
          aria-live="polite"
          aria-atomic="true"
          style={{
            position: "absolute",
            width: 1,
            height: 1,
            overflow: "hidden",
            clipPath: "inset(50%)",
          }}
        >
          {sortStatus}
        </span>
      )}
      <Table
        className={clsx(styles.table, className)}
        aria-busy={isLoading || undefined}
      >
        <Table.Thead hidden={tableStyles?.hideHeader}>
          {instance.getHeaderGroups().map((headerGroup) => (
            <Table.Tr key={headerGroup.id}>
              {customHeadersRenderer
                ? customHeadersRenderer(headerGroup.headers)
                : renderDefaultHeaders(
                    headerGroup.headers,
                    tableSupportsSorting,
                    setSortStatus,
                  )}
            </Table.Tr>
          ))}
        </Table.Thead>
        <Table.Tbody>{body}</Table.Tbody>
      </Table>
    </Box>
  );
}
