import {
  FunctionComponent,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  Box,
  Button,
  Center,
  Group,
  Image,
  Stack,
  Text,
  Title,
  UnstyledButton,
} from "@mantine/core";
import {
  faArrowRight,
  faPlay,
  faXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import type { WhatsNewSlide } from "@/data/whatsNew";
import { useModals, withModal } from "@/modules/modals";
import { ModalIdContext } from "@/modules/modals/WithModal";
import { navigateApp } from "@/utilities/whatsNew";
import styles from "./WhatsNewModal.module.scss";

export interface WhatsNewViewProps {
  version: string;
  slides: WhatsNewSlide[];
  /**
   * Navigation callback for slide CTAs. Defaults to the live app-navigate bridge; modals
   * render outside the Router so the modal can't use `useNavigate()` itself. Overridable
   * for testing.
   */
  onNavigate?: (to: string) => void;
}

export const WhatsNewView: FunctionComponent<WhatsNewViewProps> = ({
  version,
  slides,
  onNavigate = navigateApp,
}) => {
  const [index, setIndex] = useState(0);
  const [theaterOpen, setTheaterOpen] = useState(false);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const previewButtonRef = useRef<HTMLButtonElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const modalId = useContext(ModalIdContext);
  const { closeSelf, updateModal } = useModals();

  const closeTheater = useCallback((restoreFocus = true) => {
    const video = videoRef.current;
    if (video && typeof video.pause === "function") {
      video.pause();
    }
    const dialog = dialogRef.current;
    if (dialog) {
      if (typeof dialog.close === "function" && dialog.open) {
        dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
    }
    backdropPointerDownRef.current = false;
    setTheaterOpen(false);
    if (restoreFocus) {
      window.setTimeout(() => previewButtonRef.current?.focus(), 0);
    }
  }, []);

  useEffect(() => {
    if (!theaterOpen) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute("open", "");
    }
    videoRef.current?.focus();
  }, [theaterOpen]);

  const attachVideoRef = useCallback((node: HTMLVideoElement | null) => {
    videoRef.current = node;
    if (!node) {
      return;
    }
    node.muted = false;
    node.volume = 1;
    if (typeof node.play === "function") {
      void Promise.resolve(node.play()).catch(() => undefined);
    }
    return () => {
      if (typeof node.pause === "function") {
        node.pause();
      }
      if (videoRef.current === node) {
        videoRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!modalId) {
      return;
    }
    updateModal({
      modalId,
      closeOnEscape: !theaterOpen,
      trapFocus: !theaterOpen,
    });
  }, [modalId, theaterOpen, updateModal]);

  useEffect(() => {
    if (!theaterOpen) {
      return;
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeTheater();
      }
    };

    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, [theaterOpen, closeTheater]);

  if (slides.length === 0) {
    return null;
  }

  const slide = slides[index];
  const isFirst = index === 0;
  const isLast = index === slides.length - 1;
  const goTo = (next: number) => {
    closeTheater(false);
    setIndex(Math.max(0, Math.min(slides.length - 1, next)));
  };

  const activeVideo = slide.video;

  return (
    <>
      <Stack gap="md">
        <Text size="xs" c="var(--bz-text-tertiary)">
          What&apos;s new in Bazarr+ {version}
        </Text>

        <Center mih={120}>
          {activeVideo ? (
            <UnstyledButton
              ref={previewButtonRef}
              type="button"
              data-autofocus
              className={styles.videoPreview}
              aria-label={activeVideo.playLabel ?? `Play ${slide.title}`}
              onClick={() => setTheaterOpen(true)}
            >
              <img
                src={activeVideo.poster}
                alt={slide.title}
                className={styles.posterImage}
              />
              <span className={styles.playOverlay} aria-hidden="true">
                <span className={styles.playBadge}>
                  <FontAwesomeIcon icon={faPlay} size="lg" />
                </span>
              </span>
            </UnstyledButton>
          ) : slide.image ? (
            <Image
              src={slide.image}
              alt={slide.title}
              mah={180}
              fit="contain"
              radius="md"
            />
          ) : slide.icon ? (
            <FontAwesomeIcon
              icon={slide.icon}
              size="3x"
              style={{ color: "var(--bz-text-primary)" }}
            />
          ) : null}
        </Center>

        <Title order={4}>{slide.title}</Title>
        <Text c="var(--bz-text-secondary)">{slide.body}</Text>

        {slide.cta ? (
          <Button
            variant="light"
            rightSection={<FontAwesomeIcon icon={faArrowRight} />}
            onClick={() => {
              const to = slide.cta!.to;
              closeSelf();
              // Navigate on the next tick so the router transition isn't aborted by this
              // modal subtree unmounting (otherwise the URL changes but the view doesn't).
              window.setTimeout(() => onNavigate?.(to), 0);
            }}
          >
            {slide.cta.label}
          </Button>
        ) : null}

        <Group justify="center" gap="xs" mt="xs">
          {slides.map((s, i) => (
            <UnstyledButton
              key={`${s.title}-${i}`}
              aria-label={`Go to update ${i + 1}`}
              aria-current={i === index}
              onClick={() => goTo(i)}
            >
              <Box
                w={8}
                h={8}
                style={{
                  borderRadius: 9999,
                  backgroundColor:
                    i === index
                      ? "var(--bz-text-primary)"
                      : "var(--bz-text-disabled)",
                  transition: "background-color var(--bz-duration-fast)",
                }}
              />
            </UnstyledButton>
          ))}
        </Group>

        <Group justify="space-between" mt="xs">
          <Button
            variant="default"
            disabled={isFirst}
            onClick={() => goTo(index - 1)}
          >
            Back
          </Button>
          {isLast ? (
            <Button onClick={() => closeSelf()}>Got it</Button>
          ) : (
            <Button onClick={() => goTo(index + 1)}>Next</Button>
          )}
        </Group>
      </Stack>

      {theaterOpen && activeVideo ? (
        <dialog
          ref={dialogRef}
          className={styles.theaterBackdrop}
          aria-label={slide.title}
          data-testid="whats-new-video-theater"
          {...({ closedby: "any" } as Record<string, string>)}
          onCancel={(event) => {
            event.preventDefault();
            closeTheater();
          }}
          onClose={() => {
            if (theaterOpen) {
              closeTheater();
            }
          }}
          onMouseDown={(event) => {
            backdropPointerDownRef.current =
              event.target === event.currentTarget;
          }}
          onClick={(event) => {
            const supportsNativeClosedBy =
              typeof HTMLDialogElement !== "undefined" &&
              "closedBy" in HTMLDialogElement.prototype;
            if (
              !supportsNativeClosedBy &&
              backdropPointerDownRef.current &&
              event.target === event.currentTarget
            ) {
              closeTheater();
            }
            backdropPointerDownRef.current = false;
          }}
        >
          <button
            type="button"
            className={styles.theaterClose}
            aria-label="Close video"
            onClick={(event) => {
              event.stopPropagation();
              closeTheater();
            }}
          >
            <FontAwesomeIcon icon={faXmark} size="lg" />
          </button>
          <div className={styles.theaterStage}>
            <video
              ref={attachVideoRef}
              data-testid="whats-new-video-player"
              tabIndex={0}
              className={styles.theaterVideo}
              src={activeVideo.src}
              poster={activeVideo.poster}
              controls
              autoPlay
              playsInline
              muted={false}
            />
          </div>
        </dialog>
      ) : null}
    </>
  );
};

export const WhatsNewModal = withModal(WhatsNewView, "whats-new", {
  size: "md",
  title: "What's New",
});
