import BaseApi from "./base";
import { blacklistParams, blacklistRemovalRequest } from "./blacklist";
import { libraryParams, LibraryRow, LibraryScope } from "./library";

class MovieApi extends BaseApi {
  constructor() {
    super("/movies");
  }

  async blacklist(scope: Blacklist.Scope = {}, signal?: AbortSignal) {
    const response = await this.get<DataWrapper<Blacklist.Movie[]>>(
      "/blacklist",
      blacklistParams(scope),
      signal,
    );
    return response.data;
  }

  async addBlacklist(radarrid: number, form: FormType.AddBlacklist) {
    await this.post("/blacklist", form, { radarrid });
  }

  async blacklistSourceOptions(signal?: AbortSignal) {
    const response = await this.get<{
      source_filters?: Blacklist.SourceOption[];
    }>("/blacklist", { sources: 1, length: 1 }, signal);
    return response.source_filters ?? [];
  }

  async deleteBlacklist(removal: Blacklist.Removal) {
    const { form, params } = blacklistRemovalRequest(removal);
    await this.delete("/blacklist", form, params);
  }

  async movies(ids?: number[]) {
    // Fetch by the canonical local id (#156); the backend dual-accepts id[] and
    // the legacy radarrid[]. id == radarrId on a single default instance.
    const response = await this.get<DataWrapperWithTotal<Item.Movie>>("", {
      id: ids,
    });
    return response.data;
  }

  async moviesBy(params: Parameter.Range, includeScores = false) {
    // scores=1 is opt-in: it asks the backend to compute and attach each movie's
    // lowest_subtitle_score, which the list score filter and column read.
    const response = await this.get<DataWrapperWithTotal<Item.Movie>>("", {
      ...params,
      ...(includeScores ? { scores: 1 } : {}),
    });
    return response;
  }

  library(range: Parameter.Range, includeScores: boolean, scope: LibraryScope) {
    return this.get<DataWrapperWithTotal<LibraryRow<Item.Movie>>>(
      "",
      libraryParams(range, includeScores, scope),
    );
  }

  async modify(form: FormType.ModifyItem) {
    await this.postRaw("", {
      id: form.id,
      ...(form.profileid !== undefined ? { profileid: form.profileid } : {}),
      ...(form.whisper_fallback !== undefined
        ? { whisper_fallback: form.whisper_fallback }
        : {}),
    });
  }

  async wanted(
    params: Parameter.Range,
    includeSources: false,
  ): Promise<DataWrapperWithTotal<Wanted.Movie>>;
  async wanted(
    params: Wanted.Range,
    includeSources?: boolean,
  ): Promise<DataWrapperWithTotal<Wanted.MovieRow>>;
  async wanted({ sourceKeys, ...params }: Wanted.Range, includeSources = true) {
    return this.get<DataWrapperWithTotal<Wanted.MovieRow>>("/wanted", {
      ...params,
      sources: includeSources ? 1 : undefined,
      source_key: sourceKeys,
    });
  }

  async wantedBy(radarrid: number[]) {
    const response = await this.get<DataWrapperWithTotal<Wanted.Movie>>(
      "/wanted",
      {
        radarrid,
      },
    );
    return response;
  }

  async history({
    includeEmbedded,
    includeSources,
    sourceKeys,
    ...params
  }: History.Range) {
    return this.get<History.Page<History.MovieRow>>("/history", {
      ...params,
      include_embedded: includeEmbedded,
      sources: includeSources ? 1 : undefined,
      source_key: sourceKeys,
    });
  }

  async historyBy(id: number) {
    const response = await this.get<DataWrapperWithTotal<History.Movie>>(
      "/history",
      // Detail views need the Embedded Source rows the paginated history
      // hides by default: the movie table reads their score and provider.
      { id, include_embedded: true, length: -1 },
    );
    return response.data;
  }

  async action(action: FormType.MoviesAction) {
    const response = await this.patch<{ job_id: number | null } | undefined>(
      "",
      action,
    );
    return response.data;
  }

  async downloadSubtitles(
    radarrid: number,
    form: FormType.Subtitle,
    arrInstanceId?: number,
  ) {
    // arr_instance_id (#156) routes the search/download to the owning instance.
    await this.patch("/subtitles", form, {
      radarrid,
      arr_instance_id: arrInstanceId,
    });
  }

  async downloadSubtitlesArchive(
    radarrid: number,
    options: { language?: string; arrInstanceId?: number } = {},
  ) {
    // Zip of the movie's external subtitle files, optionally one base language.
    return this.getBlob(`/${radarrid}/subtitles/download`, {
      language: options.language,
      arr_instance_id: options.arrInstanceId,
    });
  }

  async uploadSubtitles(
    radarrid: number,
    form: FormType.UploadSubtitle,
    arrInstanceId?: number,
  ) {
    // arr_instance_id (#156) scopes the action to the owning instance; the
    // backend treats it as optional (None = legacy/single-instance).
    await this.post("/subtitles", form, {
      radarrid,
      arr_instance_id: arrInstanceId,
    });
  }

  async deleteSubtitles(
    radarrid: number,
    form: FormType.DeleteSubtitle,
    arrInstanceId?: number,
  ) {
    await this.delete("/subtitles", form, {
      radarrid,
      arr_instance_id: arrInstanceId,
    });
  }

  async transcribeWithWhisper(
    radarrid: number,
    form: FormType.WhisperTranscribe,
    arrInstanceId?: number,
  ) {
    const response = await this.postRaw<{
      queued: boolean;
      job_id: number | null;
      session?: string;
    }>("/whisper", {
      radarrid,
      arr_instance_id: arrInstanceId,
      ...form,
    });
    return response.data;
  }
}

const movieApi = new MovieApi();
export default movieApi;
