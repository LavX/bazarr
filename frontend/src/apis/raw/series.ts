import BaseApi from "./base";
import { libraryParams, LibraryRow, LibraryScope } from "./library";

class SeriesApi extends BaseApi {
  constructor() {
    super("/series");
  }

  async series(ids?: number[]) {
    // Fetch by the canonical local id (#156); backend dual-accepts id[] and the
    // legacy seriesid[]. id == sonarrSeriesId on a single default instance.
    const response = await this.get<DataWrapperWithTotal<Item.Series>>("", {
      id: ids,
    });
    return response.data;
  }

  async seriesBy(params: Parameter.Range, includeScores = false) {
    // scores=1 is opt-in: it asks the backend to compute and attach each series'
    // lowest_subtitle_score, which the list score filter and column read.
    const response = await this.get<DataWrapperWithTotal<Item.Series>>("", {
      ...params,
      ...(includeScores ? { scores: 1 } : {}),
    });
    return response;
  }

  library(range: Parameter.Range, includeScores: boolean, scope: LibraryScope) {
    return this.get<DataWrapperWithTotal<LibraryRow<Item.Series>>>(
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

  async action(form: FormType.SeriesAction) {
    const response = await this.patch<{ job_id: number | null } | undefined>(
      "",
      form,
    );
    return response.data;
  }

  async downloadSubtitlesArchive(
    seriesid: number,
    options: {
      season?: number;
      language?: string;
      arrInstanceId?: number;
    } = {},
  ) {
    // Zip of the series' external subtitle files, optionally narrowed to one
    // season and/or one base language.
    return this.getBlob(`/${seriesid}/subtitles/download`, {
      season: options.season,
      language: options.language,
      arr_instance_id: options.arrInstanceId,
    });
  }
}

const seriesApi = new SeriesApi();
export default seriesApi;
