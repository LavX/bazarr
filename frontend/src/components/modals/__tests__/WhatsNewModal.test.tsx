import { FunctionComponent } from "react";
import { fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { WhatsNewModal, WhatsNewView } from "@/components/modals/WhatsNewModal";
import type { WhatsNewSlide } from "@/data/whatsNew";
import { useModals } from "@/modules/modals";
import { customRender, screen, waitFor } from "@/tests";

const SLIDES: WhatsNewSlide[] = [
  { title: "Combined subtitles", body: "Merge multiple SRTs into one track." },
  {
    title: "Provider Hub opt-in",
    body: "Startup auto-install is now off by default.",
    cta: { label: "Open Settings", to: "/settings/general" },
  },
];

const VIDEO_SLIDES: WhatsNewSlide[] = [
  {
    title: "Watch the Bazarr+ 2.8.0 Cortex preview",
    body: "Play the release video or step through the slides.",
    image: "/poster.webp",
    video: {
      src: "/release.mp4",
      poster: "/poster.webp",
      playLabel: "Play release film",
    },
  },
  ...SLIDES,
];

const ModalOpener: FunctionComponent<{ slides: WhatsNewSlide[] }> = ({
  slides,
}) => {
  const modals = useModals();
  return (
    <button
      type="button"
      onClick={() =>
        modals.openContextModal(WhatsNewModal, { version: "2.8.0", slides })
      }
    >
      Open modal
    </button>
  );
};

describe("WhatsNewView wizard", () => {
  it("starts on the first slide with Back disabled", () => {
    customRender(<WhatsNewView version="2.4.0" slides={SLIDES} />);

    expect(screen.getByText("Combined subtitles")).toBeInTheDocument();
    expect(screen.queryByText("Provider Hub opt-in")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /back/i })).toBeDisabled();
  });

  it("renders one progress dot per slide", () => {
    customRender(<WhatsNewView version="2.4.0" slides={SLIDES} />);
    expect(
      screen.getAllByRole("button", { name: /go to update/i }),
    ).toHaveLength(SLIDES.length);
  });

  it("advances with Next and goes back with Back", async () => {
    const user = userEvent.setup();
    customRender(<WhatsNewView version="2.4.0" slides={SLIDES} />);

    await user.click(screen.getByRole("button", { name: /next/i }));
    expect(screen.getByText("Provider Hub opt-in")).toBeInTheDocument();
    expect(screen.queryByText("Combined subtitles")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /back/i }));
    expect(screen.getByText("Combined subtitles")).toBeInTheDocument();
  });

  it("shows a finish button (not Next) on the last slide", async () => {
    const user = userEvent.setup();
    customRender(<WhatsNewView version="2.4.0" slides={SLIDES} />);

    await user.click(screen.getByRole("button", { name: /next/i }));

    expect(
      screen.queryByRole("button", { name: /next/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /got it/i })).toBeInTheDocument();
  });

  it("renders the slide CTA when present", async () => {
    const user = userEvent.setup();
    customRender(<WhatsNewView version="2.4.0" slides={SLIDES} />);

    expect(
      screen.queryByRole("button", { name: "Open Settings" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /next/i }));
    expect(
      screen.getByRole("button", { name: "Open Settings" }),
    ).toBeInTheDocument();
  });

  it("invokes onNavigate with the CTA target when the CTA is clicked", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    customRender(
      <WhatsNewView version="2.4.0" slides={SLIDES} onNavigate={onNavigate} />,
    );

    await user.click(screen.getByRole("button", { name: /next/i }));
    await user.click(screen.getByRole("button", { name: "Open Settings" }));
    await waitFor(() =>
      expect(onNavigate).toHaveBeenCalledWith("/settings/general"),
    );
  });

  it("opens a dark cinema video overlay with sound when a video slide is clicked and closes cleanly", async () => {
    const user = userEvent.setup();
    const playSpy = vi
      .spyOn(HTMLMediaElement.prototype, "play")
      .mockResolvedValue(undefined);
    const pauseSpy = vi
      .spyOn(HTMLMediaElement.prototype, "pause")
      .mockImplementation(() => undefined);

    try {
      customRender(<WhatsNewView version="2.8.0" slides={VIDEO_SLIDES} />);

      expect(
        screen.queryByTestId("whats-new-video-theater"),
      ).not.toBeInTheDocument();

      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );

      const theater = screen.getByTestId("whats-new-video-theater");
      expect(theater).toBeInTheDocument();

      const video = screen.getByTestId(
        "whats-new-video-player",
      ) as HTMLVideoElement;
      expect(video).toHaveAttribute("src", "/release.mp4");
      expect(video.muted).toBe(false);
      expect(playSpy).toHaveBeenCalled();

      // Dragging from the video out onto the backdrop must not dismiss the theater
      fireEvent.mouseDown(video);
      fireEvent.click(theater);
      expect(screen.getByTestId("whats-new-video-theater")).toBeInTheDocument();

      await user.keyboard("{Escape}");
      expect(
        screen.queryByTestId("whats-new-video-theater"),
      ).not.toBeInTheDocument();
      expect(pauseSpy).toHaveBeenCalled();

      // Reopen and close via the close button
      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );
      expect(screen.getByTestId("whats-new-video-theater")).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Close video" }));
      expect(
        screen.queryByTestId("whats-new-video-theater"),
      ).not.toBeInTheDocument();

      // Reopen and close via direct backdrop click
      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );
      await user.click(screen.getByTestId("whats-new-video-theater"));
      expect(
        screen.queryByTestId("whats-new-video-theater"),
      ).not.toBeInTheDocument();
    } finally {
      playSpy.mockRestore();
      pauseSpy.mockRestore();
    }
  });

  it("closes only the theater on Escape when opened inside ModalsProvider, then closes the modal on a second Escape", async () => {
    const user = userEvent.setup();
    const playSpy = vi
      .spyOn(HTMLMediaElement.prototype, "play")
      .mockResolvedValue(undefined);
    const pauseSpy = vi
      .spyOn(HTMLMediaElement.prototype, "pause")
      .mockImplementation(() => undefined);

    try {
      customRender(<ModalOpener slides={VIDEO_SLIDES} />);

      await user.click(screen.getByRole("button", { name: "Open modal" }));
      const previewButton = await screen.findByRole("button", {
        name: "Play release film",
      });

      await user.click(previewButton);
      const video = screen.getByTestId("whats-new-video-player");

      await waitFor(() => expect(video).toHaveFocus());

      // First Escape closes only the theater; the What's New modal stays open and regains focus
      await user.keyboard("{Escape}");
      expect(
        screen.queryByTestId("whats-new-video-theater"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText("Watch the Bazarr+ 2.8.0 Cortex preview"),
      ).toBeInTheDocument();
      await waitFor(() => expect(previewButton).toHaveFocus());

      // Second Escape closes the What's New modal itself
      await user.keyboard("{Escape}");
      await waitFor(() =>
        expect(
          screen.queryByText("Watch the Bazarr+ 2.8.0 Cortex preview"),
        ).not.toBeInTheDocument(),
      );
    } finally {
      playSpy.mockRestore();
      pauseSpy.mockRestore();
    }
  });

  it("handles play() returning either a rejected promise or undefined without failing", async () => {
    const user = userEvent.setup();
    const playSpy = vi
      .spyOn(HTMLMediaElement.prototype, "play")
      .mockRejectedValue(new Error("Autoplay blocked"));
    const pauseSpy = vi
      .spyOn(HTMLMediaElement.prototype, "pause")
      .mockImplementation(() => undefined);

    try {
      customRender(<WhatsNewView version="2.8.0" slides={VIDEO_SLIDES} />);

      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );
      expect(screen.getByTestId("whats-new-video-theater")).toBeInTheDocument();
      expect(playSpy).toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: "Close video" }));

      playSpy.mockClear();
      playSpy.mockReturnValue(undefined as unknown as Promise<void>);

      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );
      expect(screen.getByTestId("whats-new-video-theater")).toBeInTheDocument();
      expect(playSpy).toHaveBeenCalled();
    } finally {
      playSpy.mockRestore();
      pauseSpy.mockRestore();
    }
  });

  it("dismisses the video theater on backdrop click even when HTMLDialogElement.prototype.closedBy exists", async () => {
    const user = userEvent.setup();
    const playSpy = vi
      .spyOn(HTMLMediaElement.prototype, "play")
      .mockResolvedValue(undefined);
    const pauseSpy = vi
      .spyOn(HTMLMediaElement.prototype, "pause")
      .mockImplementation(() => undefined);

    const hadClosedBy = Object.prototype.hasOwnProperty.call(
      HTMLDialogElement.prototype,
      "closedBy",
    );
    const originalDescriptor = Object.getOwnPropertyDescriptor(
      HTMLDialogElement.prototype,
      "closedBy",
    );
    Object.defineProperty(HTMLDialogElement.prototype, "closedBy", {
      configurable: true,
      get: () => "any",
    });

    try {
      customRender(<WhatsNewView version="2.8.0" slides={VIDEO_SLIDES} />);

      await user.click(
        screen.getByRole("button", { name: "Play release film" }),
      );
      const theater = screen.getByTestId("whats-new-video-theater");
      expect(theater).toBeInTheDocument();

      await user.click(theater);

      await waitFor(() =>
        expect(
          screen.queryByTestId("whats-new-video-theater"),
        ).not.toBeInTheDocument(),
      );
    } finally {
      if (hadClosedBy && originalDescriptor) {
        Object.defineProperty(
          HTMLDialogElement.prototype,
          "closedBy",
          originalDescriptor,
        );
      } else {
        delete (
          HTMLDialogElement.prototype as unknown as Record<string, unknown>
        ).closedBy;
      }
      playSpy.mockRestore();
      pauseSpy.mockRestore();
    }
  });
});
