import { FunctionComponent } from "react";
import { Navigate, useLocation } from "react-router";

/** The page moved to the generic plugin settings route; old links and bookmarks land there. */
const SettingsWhisperAIView: FunctionComponent = () => {
  const { search, hash } = useLocation();
  return <Navigate to={`/settings/plugins/whisper${search}${hash}`} replace />;
};

export default SettingsWhisperAIView;
