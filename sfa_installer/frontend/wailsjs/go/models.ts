export namespace main {
	
	export class AppInfo {
	    version: string;
	    default_base_url: string;
	    base_url: string;
	    helper_code: string;
	    code_from_filename: boolean;
	    executable_name: string;
	    hdc_ready: boolean;
	    hdc_source: string;
	    hdc_error: string;
	    platform: string;
	
	    static createFrom(source: any = {}) {
	        return new AppInfo(source);
	    }
	
	    constructor(source: any = {}) {
	        if ('string' === typeof source) source = JSON.parse(source);
	        this.version = source["version"];
	        this.default_base_url = source["default_base_url"];
	        this.base_url = source["base_url"];
	        this.helper_code = source["helper_code"];
	        this.code_from_filename = source["code_from_filename"];
	        this.executable_name = source["executable_name"];
	        this.hdc_ready = source["hdc_ready"];
	        this.hdc_source = source["hdc_source"];
	        this.hdc_error = source["hdc_error"];
	        this.platform = source["platform"];
	    }
	}
	export class ReadUDIDResult {
	    udid: string;
	    target: string;
	
	    static createFrom(source: any = {}) {
	        return new ReadUDIDResult(source);
	    }
	
	    constructor(source: any = {}) {
	        if ('string' === typeof source) source = JSON.parse(source);
	        this.udid = source["udid"];
	        this.target = source["target"];
	    }
	}
	export class SelfTestReport {
	    version: string;
	    executable_name: string;
	    helper_code?: string;
	    code_from_filename: boolean;
	    hdc_ready: boolean;
	    hdc_source: string;
	    hdc_path?: string;
	    hdc_error?: string;
	    base_url: string;
	
	    static createFrom(source: any = {}) {
	        return new SelfTestReport(source);
	    }
	
	    constructor(source: any = {}) {
	        if ('string' === typeof source) source = JSON.parse(source);
	        this.version = source["version"];
	        this.executable_name = source["executable_name"];
	        this.helper_code = source["helper_code"];
	        this.code_from_filename = source["code_from_filename"];
	        this.hdc_ready = source["hdc_ready"];
	        this.hdc_source = source["hdc_source"];
	        this.hdc_path = source["hdc_path"];
	        this.hdc_error = source["hdc_error"];
	        this.base_url = source["base_url"];
	    }
	}

}

