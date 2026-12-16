import { FunctionComponent, useCallback, useRef } from "react";
import { Container, Group } from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { showNotification } from "@mantine/notifications";
import {
  faCloudUploadAlt,
  faFileArchive,
} from "@fortawesome/free-solid-svg-icons";
import {
  useCreateBackups,
  useSystemBackups,
  useUploadBackups,
} from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import { FullPageDropzone, Toolbox } from "@/components";
import { QueryOverlay } from "@/components/async";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { notification } from "@/modules/notification";
import Table from "./table";

const SystemBackupsView: FunctionComponent = () => {
  const backups = useSystemBackups();

  const { mutate: backup, isPending: isResetting } = useCreateBackups();
  const { mutate: upload, isPending: isUploading } = useUploadBackups();
  const runGated = useGatedAction();

  const openDropzone = useRef<(() => void) | null>(null);

  const onDrop = useCallback(
    (files: File[]) => {
      if (files.length !== 1) {
        showNotification(
          notification.warn(
            "Cannot Upload Backup",
            "Select a single backup archive at a time",
          ),
        );
        return;
      }
      const file = files[0];
      void runGated(() => upload(file), "upload a backup archive");
    },
    [runGated, upload],
  );

  useDocumentTitle(`Backups - ${useAppTitle()} (System)`);

  return (
    <QueryOverlay result={backups}>
      <Container fluid px={0}>
        <FullPageDropzone
          openRef={openDropzone}
          active={!isUploading}
          onDrop={onDrop}
          title="Upload Backup"
          description="Drop a Bazarr backup archive (.zip) to upload"
          accept=".zip,application/zip"
          multiple={false}
        />
        <Toolbox>
          <Group gap="xs">
            <Toolbox.Button
              icon={faFileArchive}
              loading={isResetting}
              onClick={() => backup()}
            >
              Backup Now
            </Toolbox.Button>
            <Toolbox.Button
              icon={faCloudUploadAlt}
              loading={isUploading}
              onClick={() => openDropzone.current?.()}
            >
              Upload
            </Toolbox.Button>
          </Group>
        </Toolbox>
        <Table backups={backups.data ?? []}></Table>
      </Container>
    </QueryOverlay>
  );
};

export default SystemBackupsView;
