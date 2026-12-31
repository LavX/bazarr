import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import {
  hashKey,
  QueryKey,
  useQuery,
  useQueryClient,
  UseQueryResult,
} from "@tanstack/react-query";
import { GetItemId, useOnValueChange } from "@/utilities";
import { usePageSize } from "@/utilities/storage";
import { QueryKeys } from "./keys";

export type UsePaginationQueryResult<T extends object> = UseQueryResult<
  DataWrapperWithTotal<T>
> & {
  controls: {
    gotoPage: (index: number) => void;
    setPageSize: (size: number) => void;
  };
  paginationStatus: {
    isPageLoading: boolean;
    totalCount: number;
    pageSize: number;
    pageCount: number;
    page: number;
    fetchAll: boolean;
  };
  // The all-rows entry behind this result: the exact key and fetcher its
  // fetchAll mode uses, plus the same enabled gate, so a view can read every
  // row (the tag filter's options) without paginating and share the cache
  // entry an active filter switches to instead of requesting the rows twice.
  allRows: {
    queryKey: QueryKey;
    queryFn: () => Promise<DataWrapperWithTotal<T>>;
    enabled: boolean;
  };
};

export function usePaginationQuery<
  TObject extends object = object,
  TQueryKey extends QueryKey = QueryKey,
>(
  queryKey: TQueryKey,
  queryFn: RangeQuery<TObject>,
  cacheIndividual = true,
  fetchAll = false,
  enabled = true,
  // When the caller opts into the extra score aggregate (scores=1), it belongs
  // in the react-query key so the with-scores and without-scores reads are
  // cached apart and toggling the score filter refetches. It rides the range
  // key rather than the base key, which would break the [...queryKey, id]
  // individual cache the detail pages read.
  includeScores = false,
  isolateScopes = false,
  individualKey?: (item: TObject) => QueryKey,
): UsePaginationQueryResult<TObject> {
  const client = useQueryClient();

  const [searchParams] = useSearchParams();

  // The URL always carries a 1-based page; clamp missing/0/negative/NaN values
  // to page 1 (index 0) so the first request never sends a negative or NaN
  // start (the out-of-bounds clamp effect only runs after the first response).
  const rawPage = Number(searchParams.get("page"));
  const urlPage =
    Number.isFinite(rawPage) && rawPage >= 1 ? Math.floor(rawPage) - 1 : 0;
  const [page, setIndex] = useState(urlPage);
  const [lastUrlPage, setLastUrlPage] = useState(urlPage);
  if (lastUrlPage !== urlPage) {
    // A filter can change its scope and clear the URL page in one navigation.
    // Apply that page before committing a request for the new scope.
    setLastUrlPage(urlPage);
    setIndex(urlPage);
  }

  // The global setting is the default; a per-table selection (null = unset)
  // overrides it so the same size drives the fetch, page count and clamp.
  const globalPageSize = usePageSize();
  const [selectedPageSize, setSelectedPageSize] = useState<number | null>(null);
  const pageSize = selectedPageSize ?? globalPageSize;

  const setPageSize = useCallback((size: number) => {
    setSelectedPageSize(size);
    setIndex(0);
  }, []);

  // Reset to page 0 when switching between fetchAll modes
  const prevFetchAllRef = useRef(fetchAll);
  useEffect(() => {
    if (prevFetchAllRef.current !== fetchAll) {
      setIndex(0);
    }
    prevFetchAllRef.current = fetchAll;
  }, [fetchAll]);

  const start = fetchAll ? 0 : page * pageSize;
  const length = fetchAll ? -1 : pageSize;
  const rangeKeyParams = fetchAll ? { all: true } : { start, size: pageSize };
  // The all-rows entry the tag options read is the same range read, so it
  // carries the score flag too and never shares a cache entry with the
  // without-scores read.
  const allRowsKey = [
    ...queryKey,
    QueryKeys.Range,
    includeScores ? { all: true, scores: true } : { all: true },
  ];

  const results = useQuery({
    enabled,
    ...(isolateScopes && {
      placeholderData: (
        previous: DataWrapperWithTotal<TObject> | undefined,
        query: { queryKey: QueryKey } | undefined,
      ) =>
        query && hashKey(query.queryKey.slice(0, -2)) === hashKey(queryKey)
          ? previous
          : undefined,
    }),
    queryKey: [
      ...queryKey,
      QueryKeys.Range,
      includeScores ? { ...rangeKeyParams, scores: true } : rangeKeyParams,
    ],

    queryFn: () => {
      const param: Parameter.Range = {
        start,
        length,
      };
      return queryFn(param);
    },
  });

  const { data } = results;

  useEffect(() => {
    if (!results.isSuccess || !results.data || !cacheIndividual) {
      return;
    }
    const items = results.data.data;
    const seedSlice = (startIdx: number, endIdx: number) => {
      for (let i = startIdx; i < endIdx; i++) {
        const item = items[i];
        if (individualKey) {
          client.setQueryData(individualKey(item), item);
        } else {
          const id = GetItemId(item);
          if (id) client.setQueryData([...queryKey, id], item);
        }
      }
    };

    const CHUNK_SIZE = 50;
    if (items.length <= CHUNK_SIZE) {
      seedSlice(0, items.length);
      return;
    }

    let cancelled = false;
    let cursor = 0;
    let timer: number | undefined;
    const runNextChunk = () => {
      if (cancelled) return;
      const next = Math.min(items.length, cursor + CHUNK_SIZE);
      seedSlice(cursor, next);
      cursor = next;
      if (cursor < items.length) {
        timer = window.setTimeout(runNextChunk, 0);
      }
    };
    runNextChunk();

    return () => {
      cancelled = true;
      if (timer !== undefined) {
        window.clearTimeout(timer);
      }
    };
  }, [
    results.isSuccess,
    results.data,
    client,
    cacheIndividual,
    individualKey,
    queryKey,
    page,
  ]);

  const totalCount = data?.total ?? 0;
  const pageCount = Math.ceil(totalCount / pageSize);

  const gotoPage = useCallback(
    (idx: number) => {
      if (idx >= 0 && idx < pageCount) {
        setIndex(idx);
      }
    },
    [pageCount],
  );

  const [isPageLoading, setIsPageLoading] = useState(false);

  useOnValueChange(page, () => {
    if (results.isFetching) {
      setIsPageLoading(true);
    }
  });

  useEffect(() => {
    if (!results.isFetching) {
      setIsPageLoading(false);
    }
  }, [results.isFetching]);

  // Reset page index if we out of bound
  useEffect(() => {
    if (pageCount === 0) return;

    if (page >= pageCount) {
      setIndex(pageCount - 1);
    } else if (page < 0) {
      setIndex(0);
    }
  }, [page, pageCount]);

  return {
    ...results,
    paginationStatus: {
      isPageLoading,
      totalCount,
      pageCount,
      pageSize,
      page,
      fetchAll,
    },
    controls: {
      gotoPage,
      setPageSize,
    },
    allRows: {
      queryKey: allRowsKey,
      queryFn: () => queryFn({ start: 0, length: -1 }),
      enabled,
    },
  };
}
