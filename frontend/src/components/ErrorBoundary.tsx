import { Component, PropsWithChildren } from "react";
import UIError from "@/pages/errors/UIError";
import { tryRecoverChunkError } from "@/utilities/chunkReload";

interface State {
  error: Error | null;
  reloading: boolean;
}

class ErrorBoundary extends Component<PropsWithChildren, State> {
  constructor(props: object) {
    super(props);
    this.state = { error: null, reloading: false };
  }

  componentDidCatch(error: Error) {
    if (tryRecoverChunkError(error)) {
      this.setState({ error: null, reloading: true });
      return;
    }
    this.setState({ error, reloading: false });
  }

  render() {
    const { children } = this.props;
    const { error, reloading } = this.state;
    if (reloading) {
      return null;
    }
    if (error) {
      return <UIError error={error}></UIError>;
    }

    return children;
  }
}

export default ErrorBoundary;
